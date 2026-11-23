"""The web app: routing each request, signing in, and the pages from each group."""

from __future__ import annotations

import hmac
import json
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from html import escape
from urllib.parse import parse_qs, quote, urlencode, urlsplit

from ...core.ports import Notification
from ...governance.live import is_live_ref
from ...journal.challenges import stop_challenge
from ...triggers.notify import headed, ticket_ask
from ..chat import (
    ChatSummary,
    missing_key,
)
from ..connectors_ui import CALLBACK
from ..remote import Session
from .assets import _LOCKED, _SCRIPT
from .common import (
    _NO_PAGE,
    _ORDER_DONE,
    COOKIE,
    MAX_FORM,
    SIDEBAR_CHATS,
    SYMBOL,
    THEME_COOKIE,
    THEMES,
    Response,
    _back,
    _cookie,
    _for_fetch,
    _placed,
    _same,
)
from .desk import DeskPages
from .frame import MOVED, StrategyCard, status_line, subtabs
from .html import (
    _HALTED,
    _HTML_OPEN,
    _LOOSENING,
    _SIGNED_OUT,
    _STALE_FORM,
    _chat_items,
    _chat_log,
    _chat_pane,
    _more_chats,
    _page,
    _remote_html,
    _side,
    _sign_in_form,
)
from .market import MarketPages, _href
from .parts import _order_text, _quote_inner, _quote_price
from .results import ResultPages
from .settings import SettingsPages
from .signals import SignalPages, changed_intent
from .strategy import StrategyPages
from .trades import TradePages


class WebApp(
    DeskPages, SignalPages, TradePages, StrategyPages, SettingsPages, ResultPages, MarketPages
):
    """The pages and actions, as a plain function from request to response, so tests need
    no sockets. `snapshot` and `place` reach the broker; the CLI supplies both, and
    `broker_mode` says which account that is (paper or live; None when there's no broker).

    Requests run side by side: the journal guards its own connection, and a slow broker or
    price feed holds up only the pages that wait for it."""

    # -- requests ------------------------------------------------------------------------
    def handle(
        self, method: str, target: str, headers: dict[str, str], body: bytes = b"", peer: str = ""
    ) -> Response:
        """One request. `peer` is the address it came from (a proxy's, behind one)."""
        if self.remote is not None:
            resp = self._handle_remote(method, target, headers, body, peer)
            if self.remote.plan.https:  # the browser only ever comes back over https
                hsts = ("Strict-Transport-Security", "max-age=31536000")
                resp = replace(resp, headers=(*resp.headers, hsts))
        else:
            resp = self._handle(method, target, headers, body)
        if resp.content_type.startswith("text/html") and resp.body.startswith(_HTML_OPEN):
            # the theme the user picked, in the page itself: the right colours from the start
            theme = _cookie(headers.get("cookie", ""), THEME_COOKIE)
            if theme in ("light", "dark"):
                html = f'{_HTML_OPEN[:-1]} data-theme="{theme}">'
                resp = replace(resp, body=html + resp.body[len(_HTML_OPEN) :])
        return resp

    def _handle(
        self, method: str, target: str, headers: dict[str, str], body: bytes = b""
    ) -> Response:
        url = urlsplit(target)
        query = {k: v[-1] for k, v in parse_qs(url.query).items()}
        if not self._local_host(headers.get("host", "")):
            return Response(403, "this UI only answers to 127.0.0.1 or localhost")
        if url.path == "/login":
            if _same(query.get("key", ""), self.key):
                cookie = f"{self.cookie}={self.key}; HttpOnly; SameSite=Strict; Path=/"
                return Response(303, "", (("Location", "/"), ("Set-Cookie", cookie)))
            return Response(401, _page("Locked", _LOCKED))
        if url.path == CALLBACK and method == "GET":
            return self._oauth_callback(query)  # no cookie: see connectors_ui
        if not _same(_cookie(headers.get("cookie", ""), self.cookie), self.key):
            return Response(401, _page("Locked", _LOCKED))
        if method == "GET":
            # which theme button shows as chosen (the cookie, never the address)
            query["_theme"] = _cookie(headers.get("cookie", ""), THEME_COOKIE)
            return self._get(url.path, query)
        if method != "POST":
            return Response(405, "method not allowed")
        origin = headers.get("origin")
        if origin and not self._local_host(urlsplit(origin).netloc):
            return Response(403, "cross-site form refused")
        if len(body) > MAX_FORM:
            return Response(413, "form too large")
        form = {k: v[-1] for k, v in parse_qs(body.decode("utf-8", "replace")).items()}
        return self._dispatch(url.path, form, headers)

    def _dispatch(self, path: str, form: dict[str, str], headers: dict[str, str]) -> Response:
        resp = self._run_backtest(form) if path == "/backtest/run" else self._post(path, form)
        return _for_fetch(resp, headers)

    # -- remote mode -----------------------------------------------------------------------
    def _handle_remote(
        self, method: str, target: str, headers: dict[str, str], body: bytes, peer: str
    ) -> Response:
        """Remote mode's requests: through the proxy (if any), to an allowed name, signed in
        with a live session, and a form with that session's CSRF token. Then as on 127.0.0.1,
        except that a live approval or a looser setting also wants a fresh code."""
        remote = self.remote
        assert remote is not None
        url = urlsplit(target)
        query = {k: v[-1] for k, v in parse_qs(url.query).items()}
        ip, why = remote.client(peer, headers)
        if ip is None:
            return Response(403, why)
        if not remote.host_allowed(headers.get("host", "")):
            return Response(403, f"this UI only answers at {remote.plan.url(self.port)}")
        sid = _cookie(headers.get("cookie", ""), self.cookie)
        if url.path == "/login":
            if method == "POST":
                return self._sign_in(headers, body, sid, ip)
            if method != "GET":
                return Response(405, "method not allowed")
            if remote.session(sid) is not None:
                return Response(303, "", (("Location", "/"),))
            return Response(200, _page("Sign in", _sign_in_form(remote.login() is not None)))
        if url.path == CALLBACK and method == "GET":
            return self._oauth_callback(query)  # no session: see connectors_ui
        session = remote.request_session(sid, headers)
        if session is None:
            if method == "GET" and headers.get("x-opentrader") != "fetch":
                return Response(303, "", (("Location", "/login"),))
            return Response(401, _page("Signed out", _SIGNED_OUT))
        if method == "GET":
            query["_theme"] = _cookie(headers.get("cookie", ""), THEME_COOKIE)
            return self._remote_page(self._get(url.path, query), session)
        if method != "POST":
            return Response(405, "method not allowed")
        refused = self._cross_site(headers)
        if refused is not None:
            return refused
        if len(body) > MAX_FORM:
            return Response(413, "form too large")
        form = {k: v[-1] for k, v in parse_qs(body.decode("utf-8", "replace")).items()}
        if not hmac.compare_digest(form.get("_csrf", "").encode(), session.csrf.encode()):
            return Response(403, _page("Refused", _STALE_FORM))
        if url.path in ("/logout", "/logout/all"):
            if url.path == "/logout":
                remote.sign_out(sid)
            else:
                remote.sign_out_everywhere(ip)
            gone = f"{self.cookie}=; Secure; HttpOnly; SameSite=Strict; Path=/; Max-Age=0"
            return Response(303, "", (("Location", "/login"), ("Set-Cookie", gone)))
        refused = self._second_factor(url.path, form, ip)
        if refused is not None:
            return _for_fetch(refused, headers)
        return self._remote_page(self._dispatch(url.path, form, headers), session)

    def _cross_site(self, headers: dict[str, str]) -> Response | None:
        assert self.remote is not None
        origin = headers.get("origin")
        if origin and not self.remote.origin_allowed(origin):
            return Response(403, "cross-site form refused")
        if headers.get("sec-fetch-site", "") == "cross-site":
            return Response(403, "cross-site form refused")
        return None

    def _sign_in(self, headers: dict[str, str], body: bytes, sid: str, ip: str) -> Response:
        assert self.remote is not None
        refused = self._cross_site(headers)
        if refused is not None:
            return refused
        if len(body) > MAX_FORM:
            return Response(413, "form too large")
        form = {k: v[-1] for k, v in parse_qs(body.decode("utf-8", "replace")).items()}
        name = form.get("username", "").strip()[:64]
        result = self.remote.sign_in(
            name, form.get("password", "")[:1024], form.get("code", "")[:20], ip
        )
        if result.sid is None or result.session is None:
            page = _sign_in_form(self.remote.login() is not None, result.message, name)
            return Response(401, _page("Sign in", page))
        if sid:
            self.remote.sign_out(sid)  # a new id at every sign-in; the old one is void
        age = self.remote.cookie_age(result.session)
        cookie = (
            f"{self.cookie}={result.sid}; Secure; HttpOnly; SameSite=Strict; Path=/; Max-Age={age}"
        )
        return Response(303, "", (("Location", "/"), ("Set-Cookie", cookie)))

    def _remote_page(self, resp: Response, session: Session) -> Response:
        """The session's CSRF token in every form that posts (and a meta tag the script
        sends from), and a code box beside each Real money box and loosening confirm."""
        if resp.content_type.startswith("text/html"):
            return replace(resp, body=_remote_html(resp.body, session.csrf))
        if resp.content_type == "application/json" and '"html"' in resp.body:
            data = json.loads(resp.body)  # the chat log, with its Approve forms
            if isinstance(data.get("html"), str):
                data["html"] = _remote_html(data["html"], session.csrf)
                return replace(resp, body=json.dumps(data))
        return resp

    def _second_factor(self, path: str, form: dict[str, str], ip: str) -> Response | None:
        """In remote mode, a fresh code for: a live approval (any form with Real money
        ticked: the inbox, the order ticket, Close, the chat), a tool call the chat asks
        about (an MCP tool, which may trade outside the order gate), a looser risk limit
        or MCP tier, lifting the kill switch, adding a plugin to the desk (its code may run),
        and cancelling a live order (it may be a position's stop). None when none is needed
        or the code is good."""
        assert self.remote is not None
        if form.get("real_money") == "1":
            what = "live approval"
        elif form.get("confirm") == "1" and path in _LOOSENING:
            what = "looser setting"
        elif path == "/chat/answer" and form.get("yes") == "1" and self._tool_ask(form):
            what = "tool approval"
        elif path == "/resume":
            what = "resume trading"
        elif path == "/marketplace/desk" and form.get("on") == "1":
            what = "add plugin"  # its code runs, with full access to this computer
        elif path == "/strategy/new":
            what = "new strategy"  # its template may add plugins, as above
        elif path == "/strategy/live" and form.get("on") == "1":
            what = "real money on"
        elif path == "/orders/cancel" and self._live_order(form.get("order", "")[:100]):
            what = "live cancel"
        else:
            return None
        why = self.remote.check_code(form.get("code", "")[:20], ip, what)
        if why is None:
            return None
        nothing = "Nothing saved" if path.startswith("/settings/") else "Nothing placed"
        nothing = {"/resume": "Still halted", "/orders/cancel": "Not cancelled"}.get(path, nothing)
        text = f"{nothing}: {why[:1].lower()}{why[1:]}"
        token = form.get("review", "")[:40]
        if path == "/settings/risk/confirm":
            return _back(f"/settings/risk?review={token}", text)
        if path == "/settings/mcp/tier":
            return _back("/settings/mcp", text)
        if path == "/marketplace/desk":
            return _back(_href(form.get("id", "")[:80]) if form.get("id") else "/marketplace", text)
        if path == "/strategy/new":
            return _back(f"/strategy/new?from={quote(form.get('from', '')[:80])}", text)
        if path == "/strategy/live":
            return _back("/strategy", f"Real money is still off: {why[:1].lower()}{why[1:]}")
        if path == "/inbox/approve":
            return _back("/signals", text)
        if path == "/positions/close":
            symbol = form.get("symbol", "").strip().upper()
            return _back(f"/symbol?s={symbol}" if SYMBOL.match(symbol) else "/", text)
        if path == "/trade/confirm":
            with self._drafts_lock:
                draft = self._drafts.get(token)  # still under review: type the code again
            back = self._safe_back(form["back"]) if form.get("back") else ""
            back = back or (f"/symbol?s={draft.symbol}" if draft else "/symbol")
            again = f"{back}&review={token}" if back.startswith("/symbol?") and draft else back
            return _back(again, text)
        return _back(self._safe_back(form.get("back", "/")), text)

    def _live_order(self, order_id: str) -> bool:
        """Whether a Cancel is for a live account's order: True too when that can't be
        told (no account, or the order isn't listed), so the code is asked for, not skipped."""
        snap = self.snapshot()
        order = next((o for o in snap.open_orders if o.order_id == order_id), None)
        if order is not None:
            return is_live_ref(order.intent.account_ref)
        return snap.account is None or is_live_ref(snap.account.account_ref)

    def _tool_ask(self, form: dict[str, str]) -> bool:
        """Whether the chat's question is about a tool call (not an order ticket)."""
        if self.chat is None:
            return False
        ask = form.get("ask", "")
        entry = next((e for e in self.chat.state().entries if e.ask_id == ask), None)
        return entry is not None and entry.role == "ask" and not entry.card

    @property
    def cookie(self) -> str:
        """The login cookie's name. Browsers keep cookies per host, not per port, so a second
        UI on another port has its own: one login never replaces, or sees, the other's key.
        In remote mode it is a `__Host-` cookie: only ever set over https, for this host."""
        name = f"{COOKIE}_{self.port}" if self.port else COOKIE
        return f"__Host-{name}" if self.remote is not None else name

    def _local_host(self, host: str) -> bool:
        name, _, port = host.rpartition(":") if ":" in host else (host, "", "")
        if name not in ("127.0.0.1", "localhost"):
            return False
        return not self.port or port == str(self.port)

    def _pages(self) -> dict[str, Callable[[dict[str, str]], tuple[str, str]]]:
        return {
            "/": self._dashboard,
            "/start": self._start_page,
            "/signals": self._signals,
            "/trades": self._trades,
            "/trades/story": self._story,
            "/strategy": self._strategy_page,
            "/strategy/new": self._new_strategy_page,
            "/strategy/rules": self._rules_text,
            "/results": self._report,
            "/results/log": self._log,
            "/results/challenges": self._challenges,
            "/risk": self._risk,
            "/symbol": self._symbol,
            "/activity": self._activity,
            "/backtest": self._backtest,
            "/chats": self._chats,
            "/marketplace": self._marketplace,
            "/marketplace/plugin": self._plugin_page,
            "/settings": self._settings,
            "/settings/doctor": self._doctor_page,
            "/settings/rules": self._rules_page,
            "/settings/automation": self._automation_page,
            "/settings/notify": self._notify_page,
            "/settings/risk": self._risk,
            "/settings/usage": self._usage_page,
            "/settings/mcp": self._mcp_page,
            "/settings/library": self._library_page,
            "/settings/connectors": self._connectors_page,
        }

    def _get(self, path: str, query: dict[str, str]) -> Response:
        if path == "/app.js":
            return Response(200, _SCRIPT, (), "text/javascript; charset=utf-8")
        if path == "/chat/log":
            if self.chat is None:
                return Response(404, "{}", (), "application/json")
            state = self.chat.state()
            data = {
                "v": state.version,
                "busy": state.busy,
                "stopping": state.stopping,
                "model": state.uses or state.model,
                "nokey": missing_key(state.uses or state.model),
                "html": _chat_log(state),
                "halted": self.halt_path.exists(),  # so every page learns of a halt
            }
            return Response(200, json.dumps(data), (), "application/json")
        if path == "/symbol/poll":
            # the symbol page's price, every few seconds while it shows
            symbol = query.get("s", "").strip().upper()
            if self.live_quote is None or not SYMBOL.match(symbol):
                return Response(404, "{}", (), "application/json")
            found = self.live_quote(symbol)
            last = _quote_price(found.quote)
            if last is None:
                return Response(200, json.dumps({"html": None}), (), "application/json")
            html = _quote_inner(last, found.prev_close, found.quote)
            return Response(200, json.dumps({"html": html}), (), "application/json")
        if path == "/inbox/poll":
            # every page asks: the count goes in the tab's title, and new tickets can notify
            # the user's own reviews count, but never notify: they were just made on this UI
            now = datetime.now(UTC)
            pending = self.inbox.pending(now)
            strategy = self.journal.strategy
            tickets = [
                {
                    "id": i.ticket_id,
                    "title": headed(
                        Notification(ticket_ask(i), ""),
                        strategy,
                        is_live_ref(i.intent.account_ref),
                    ).title,
                    "what": f"{_order_text(i)}, from {i.origin}",
                }
                for i in pending
            ]
            n = len(pending) + len(self.open_reviews(now))
            return Response(200, json.dumps({"n": n, "tickets": tickets}), (), "application/json")
        if path in MOVED:  # an old address: the same page under its new one
            kept = urlencode({k: v for k, v in query.items() if not k.startswith("_")})
            return Response(301, "", (("Location", MOVED[path] + ("?" + kept if kept else "")),))
        page = self._pages().get(path)
        if page is None:
            return Response(404, _page("Not found", _NO_PAGE))
        title, html = page(query)
        flash = query.get("msg")
        if flash:
            where = self._where(query.get("placed", "")[:100])
            html = f'<p class="flash">{escape(flash)}{where}</p>' + html
        halted = self.halt_path.exists()
        if halted:
            html = _HALTED + html
        here = self._safe_back(f"{path}?s={query.get('s', '')}") if path == "/symbol" else path
        waiting = self._waiting(datetime.now(UTC))
        chats: list[ChatSummary] = []
        older = 0
        chat = ""
        if self.chat is not None:
            state = self.chat.state()
            every = self.chat.chats(None)
            chats, older = every[:SIDEBAR_CHATS], max(len(every) - SIDEBAR_CHATS, 0)
            chat = _chat_pane(
                state,
                here,
                self.models,
                self.playbooks,
                _chat_items(chats, self.chat, here, sheet=True) + _more_chats(older, len(chats)),
                self.teams,
                strategy=self._strategy_title(),
            )
        live = path in ("/", "/signals", "/activity", "/settings/mcp")
        loop = self.runner.state() if self.runner is not None else None
        mode = self.broker_mode() if self.broker_mode is not None else None
        side = _side(
            path,
            waiting,
            halted,
            chats,
            self.chat,
            here,
            loop,
            mode,
            older,
            query["_theme"],
            self.strategies,
        )
        top = status_line(self.calendar.session(datetime.now(UTC)), loop, halted, here)
        top += subtabs(path)
        whole = _page(title, html, side=side, chat=chat, live=live, waiting=waiting, top=top)
        return Response(200, whole)

    def _post(self, path: str, form: dict[str, str]) -> Response:
        if path in ("/inbox/approve", "/inbox/decline", "/inbox/change"):
            ticket = form.get("ticket", "")
            item = self.inbox.get(ticket, self.journal.clock())
            if item is None:
                return _back("/signals", "That ticket isn't waiting for you.")
            what = _order_text(item)
            if item.status != "pending":
                return _back("/signals", f"Nothing done: that ticket ({what}) is {item.status}.")
            if path == "/inbox/decline":
                done = self.inbox.decline(ticket, "web:local")
                text = (
                    f"Rejected {what}." if done else "Nothing done: it is being placed elsewhere."
                )
                return _back("/signals", text)
            if path == "/inbox/change":
                if self.change is None:
                    return _back("/signals", "This UI can't change tickets: approve or reject it.")
                try:
                    intent = changed_intent(item, form)
                except ValueError as exc:
                    return _back("/signals", f"Not changed: {exc}")
                return _back("/signals", f"{what}: {self.change(item, intent, 'web:local')}")
            live = is_live_ref(item.intent.account_ref)
            extra = {"live_ok": form.get("real_money") == "1"} if live else {}
            said = self.place(item, "web:local", **extra)
            text = self._order_words(said)
            back = _placed("/signals", said)
            return _back(back, text if _ORDER_DONE.match(text) else f"{what}: {text}")
        if path == "/theme":
            theme = form.get("theme", "")
            if theme not in THEMES:
                return _back(self._safe_back(form.get("back", "/")), "")
            # not a secret, so not HttpOnly; kept a year, and cleared for auto
            age = "0" if theme == "auto" else str(365 * 86400)
            cookie = f"{THEME_COOKIE}={theme}; SameSite=Strict; Path=/; Max-Age={age}"
            back = self._safe_back(form.get("back", "/"))
            return Response(303, "", (("Location", back), ("Set-Cookie", cookie)))
        if path == "/halt":
            self.halt_path.parent.mkdir(parents=True, exist_ok=True)
            self.halt_path.touch()
            self.journal.record("halted", {"by": "web:local"})
            back = self._safe_back(form.get("back", "/"))
            return _back(back, "Trading stopped: every new order, in every strategy, is blocked.")
        if path == "/resume":
            if self.halt_path.exists():
                self.halt_path.unlink()
                self.journal.record("resumed", {"by": "web:local"})
            return _back(self._safe_back(form.get("back", "/")), "Trading resumed.")
        if path == "/strategy/use":
            back = self._safe_back(form.get("back", "/"))
            if self.strategies is None or self.strategies.switch is None:
                return _back(back, "This UI can't switch strategies.")
            name = form.get("name", "")[:40]
            why = self.strategies.switch(name)
            if why:
                return _back(back, f"Still on {self._strategy_title()}: {why}")
            return _back(back, f"Now on {StrategyCard(name, '').title}.")
        if path in (
            "/strategy/new",
            "/strategy/rules",
            "/strategy/filter",
            "/strategy/scan",
            "/strategy/scan/remove",
            "/strategy/news",
            "/strategy/news/remove",
            "/strategy/archive",
            "/strategy/account",
            "/strategy/live",
        ):
            return self._post_strategy(path, form)
        if path == "/marketplace/desk":
            return _back(*self._post_desk(form))
        if path == "/marketplace/automation":
            return _back(*self._post_automation(form))
        if path == "/start/kit":
            return _back(*self._post_kit(form))
        if path == "/start/kit/hide":
            self.journal.record("kit_card_hidden", {})
            return _back("/", "Hidden. Starter kits are still on Get started, under Settings.")
        if path == "/start/hide":
            self.journal.record("onboarding_hidden", {})
            return _back("/", "Hidden. Get started is still under Settings.")

        if path == "/challenges/start":
            return self._start_challenge(form)
        if path == "/challenges/stop":
            try:
                stop_challenge(self.journal, form.get("name", "")[:60], datetime.now(UTC))
            except ValueError as exc:
                return _back("/results/challenges", str(exc).capitalize() + ".")
            return _back("/results/challenges", "Challenge stopped. It's scored as it stood.")
        if path == "/signals/new":
            return self._new_signal(form)
        if path == "/signals/retry":
            return self._retry_signal(form.get("signal", "")[:100])
        if path.startswith("/settings/"):
            return self._post_settings(path, form)
        if path.startswith("/trade/") and self.trading is not None:
            return self._post_trade(path, form)
        back = self._safe_back(form.get("back", "/"))
        if path in ("/signals/start", "/signals/stop") and self.runner is not None:
            said = self.runner.start() if path == "/signals/start" else self.runner.stop()
            return _back("/activity", said)
        if path == "/orders/cancel" and self.cancel is not None:
            return _back(back, self._order_words(self.cancel(form.get("order", "")[:100])))
        if path == "/positions/close" and self.close is not None:
            symbol = form.get("symbol", "").strip().upper()
            if not SYMBOL.match(symbol):
                return _back(back, "That isn't a symbol.")
            extra = {"live_ok": True} if form.get("real_money") == "1" else {}
            said = self.close(symbol, **extra)
            return _back(_placed(f"/symbol?s={symbol}", said), self._order_words(said))
        if path.startswith("/chat/") and self.chat is not None:
            chat = self.chat
            if path == "/chat/send":
                return _back(back, chat.send(form.get("text", "")) or "")
            if path == "/chat/answer":
                return _back(
                    back,
                    chat.answer(
                        form.get("ask", ""),
                        form.get("yes") == "1",
                        real_money=form.get("real_money") == "1",
                    ),
                )
            if path == "/chat/stop":
                return _back(back, chat.stop())
            if path == "/chat/new":
                return _back(back, chat.reset())
            if path == "/chat/open":
                return _back(back, chat.open(form.get("id", "")))
            if path == "/chat/delete":
                return _back(back, chat.delete(form.get("id", "")))
            if path == "/chat/rename":
                return _back(back, chat.rename(form.get("id", ""), form.get("title", "")))
            if path == "/chat/settings":
                playbook = form.get("playbook") or None
                if playbook is not None and playbook not in self.playbooks:
                    return _back(back, "That playbook isn't installed.")
                team = form.get("team") or None
                if team is not None and team not in self.teams:
                    return _back(back, "That team isn't installed.")
                return _back(back, chat.configure(form.get("model"), playbook, team))
        return Response(404, _page("Not found", "<p>No such action.</p>"))
