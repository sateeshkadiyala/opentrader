"""The desk pages: the account, a symbol's page and its order ticket, Get started."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from html import escape
from urllib.parse import quote

from ...core.models import (
    AssetClass,
    Order,
    OrderStatus,
    OrderType,
    Position,
    Side,
)
from ...core.options import (
    EXPIRY_EVENTS,
    is_option_symbol,
    resolve_instrument,
    underlying_of,
)
from ...core.serialize import order_from_json
from ...governance import riskfile
from ...governance.calendar import MARKET_TZ
from ...governance.live import is_live_ref
from ...governance.risk import RiskLimits
from ...journal import JournalEvent, trade_results
from ..charts import responsive_chart, sparkline
from ..chat import (
    missing_key,
    redact,
    shorten,
)
from ..trading import OptionsView, Preview
from .base import AppBase
from .common import (
    _CLOSED,
    DEFAULT_SPAN,
    EXPIRY_DAYS,
    EXPIRY_ROWS,
    QUIET_KINDS,
    REVIEW_FOR,
    SPANS,
    SYMBOL,
    Draft,
    Response,
    Snapshot,
    Step,
    SymbolData,
    _back,
    _count,
    _money,
    _placed,
    _signed,
    _when,
)
from .forms import (
    _STOPS,
    _chain,
    _changeable,
    _exit_card,
    _exit_form,
    _exit_orders,
    _exit_quantity,
    _held_options,
    _mid,
    _option_form,
    _option_ticket,
    _order_form,
    _remaining,
    _review_card,
    _trade_form,
)
from .html import _page
from .market import _code
from .parts import (
    _REAL_MONEY,
    _RESUME_ASK,
    _day_label,
    _empty,
    _mask,
    _open_risk,
    _orders,
    _positions,
    _quote_inner,
    _quote_price,
    _remember,
    _span_picker,
    _table,
    _tile,
    _today_tile,
)


class DeskPages(AppBase):
    """The desk, a symbol's page with its order ticket, and the Get started checklist."""

    # -- the user's own orders -------------------------------------------------------------
    def _post_trade(self, path: str, form: dict[str, str]) -> Response:
        """Review an order (every risk check, nothing sent), then place it on Approve, through
        the order gate. A review is good for one Approve, for REVIEW_FOR."""
        assert self.trading is not None
        if path == "/trade/preview":
            return self._preview_trade(form)
        token = form.get("review", "")[:40]
        if path not in ("/trade/discard", "/trade/confirm"):
            return Response(404, _page("Not found", "<p>No such action.</p>"))
        with self._drafts_lock:  # one Approve per review, from any page, even on a double click
            draft = self._drafts.pop(token, None)
        # back to the page the button was on: the inbox, or the symbol's page
        back = self._safe_back(form["back"]) if form.get("back") else ""
        if draft is None:
            gone = (
                "Nothing discarded: that review was already gone."
                if path == "/trade/discard"
                else "Nothing placed: that review is gone (placed or discarded). Fill it in again."
            )
            return _back(back or "/symbol", gone)
        back = back or f"/symbol?s={draft.symbol}"
        if path == "/trade/discard":
            return _back(back, "Discarded. Nothing was sent or recorded.")
        p = draft.preview
        if datetime.now(UTC) - draft.created > REVIEW_FOR:
            return _back(
                back, "Nothing placed: that review is over 15 minutes old. Review it again."
            )
        if not p.passed or p.intent is None or p.ticket is None:
            return _back(back, "Nothing placed: the risk checks blocked that order.")
        if p.ticket.review is not None and p.ticket.review.blocks:
            return _back(back, "Nothing placed: the reviewer blocked that order.")
        live = p.ticket.mode != "paper" or is_live_ref(p.intent.account_ref)
        live_ok = live and form.get("real_money") == "1"
        if live and not live_ok:
            with self._drafts_lock:  # still under review: tick the box and approve again
                self._drafts[token] = draft
            again = f"{back}&review={token}" if back.startswith("/symbol?") else back
            return _back(again, "Nothing placed: tick Real money to approve a live order.")
        text = self.trading.place(
            p.intent,
            seen=p.ticket.ref_price or p.ticket.est_price,
            live_ok=live_ok,
            cancel_first=[o.order_id for o in draft.cancels],
            reviewed=p.ticket.review,
        )
        return _back(_placed(back, text), self._order_words(text))

    def _waiting(self, now: datetime) -> int:
        """What waits for the user in the inbox: queued tickets and open order reviews."""
        return len(self.inbox.pending(now)) + len(self.open_reviews(now))

    def _where(self, order_id: str) -> str:
        """Where a placed order shows now, with links, from the order the journal recorded:
        " It's on the Desk under Positions and in the Journal." "" when it isn't known."""
        if not order_id:
            return ""
        try:
            [event] = self.journal.events(
                kind="order", order_id=order_id, newest_first=True, limit=1
            )
            o = order_from_json(event.payload["order"])
        except (KeyError, TypeError, ValueError):
            return ""
        i = o.intent
        journal = (
            f"/journal?ticket={quote(event.ticket_id)}"
            if event.ticket_id
            else f"/journal?symbol={quote(i.instrument.symbol)}"
        )
        in_journal = f'the <a href="{escape(journal)}">Journal</a>'
        desk = '<a href="/">Desk</a>'
        exits = i.stop_loss is not None or i.take_profit is not None
        if o.status in (OrderStatus.FILLED, OrderStatus.PARTIALLY_FILLED) and i.side == Side.BUY:
            under = "Positions"
            if o.status == OrderStatus.PARTIALLY_FILLED:
                under += " and Open orders"
            elif exits:
                under += " (its exits under Open orders)"
            return f" It's on the {desk} under {under} and in {in_journal}."
        if o.status in _CLOSED:
            return f" It's in {in_journal}."
        return f" It's on the {desk} under Open orders and in {in_journal}."

    def _preview_trade(self, form: dict[str, str]) -> Response:
        assert self.trading is not None
        page = form.get("page", "").strip().upper()
        if not SYMBOL.match(page):
            return _back("/symbol", "That isn't a symbol.")
        kind = form.get("kind", "")
        if kind not in ("order", "exit", "option"):
            return _back(f"/symbol?s={page}", "That isn't an order form.")
        typed = {k: v[:300] for k, v in form.items()}
        snap = self.snapshot()
        cancels: tuple[Order, ...] = ()
        replaced = ""
        risk = None
        title = {"order": f"Order ticket · {page}", "exit": "New stop or target"}.get(
            kind, "Option ticket"
        )
        if snap.account is None:
            preview = Preview(error=f"No account: {snap.error or 'no broker'}.")
        else:
            account = snap.account.account_ref
            try:
                if kind == "order":
                    intent, risk = _order_form(page, account, form)
                elif kind == "exit":
                    title, intent, cancels, replaced = _exit_form(page, account, form, snap)
                else:
                    intent = _option_form(page, account, form)
            except ValueError as exc:
                preview = Preview(error=str(exc))
            else:
                preview = self.trading.preview(intent, risk, [o.order_id for o in cancels])
        draft = Draft(page, kind, preview, typed, title, datetime.now(UTC), cancels, replaced)
        with self._drafts_lock:
            token = _remember(self._drafts, draft)
        return _back(f"/symbol?s={page}&review={token}", "")

    # -- pages ---------------------------------------------------------------------------
    def _dashboard(self, query: dict[str, str]) -> tuple[str, str]:
        now = datetime.now(UTC)
        session = self.calendar.session(now)
        market = "open" if session.open else "closed"
        why = f" ({escape(session.reason)})" if session.reason else ""
        halted = self.halt_path.exists()
        switch = (
            '<form method="post" action="/resume" class="switch"><span class="bad">Kill switch '
            f"on: no new orders.</span> {_RESUME_ASK}<button>Resume trading</button></form>"
            if halted
            else '<form method="post" action="/halt" class="switch"><span class="muted">Trading '
            'allowed.</span> <button class="danger">Halt all trading</button></form>'
        )
        dot = "good" if session.open else "muted"
        parts = [
            f'<div class="bar"><span><span class="dot {dot}"></span>The market is {market}'
            f"{why}.</span>{switch}</div>"
        ]
        snap = self.snapshot()
        if not (self.journal.count("onboarding_hidden") or self.journal.count("onboarding_done")):
            steps = self._onboarding(snap)
            done = sum(1 for st in steps if st.done)
            if done == len(steps):
                # Once every step is done the card stays gone, even if a later check fails.
                self.journal.record("onboarding_done", {})
            else:
                parts.append(
                    '<div class="card started"><strong>Get started</strong> <span '
                    f'class="muted">{done} of {len(steps)} done. Next: '
                    f"{escape(next(st.title for st in steps if not st.done))}.</span> "
                    '<a class="btn" href="/start">Continue</a>'
                    '<form method="post" action="/start/hide"><button>Hide</button></form></div>'
                )
        parts.append(self._kit_card())
        if snap.account is None:
            parts.append(f'<p class="bad">No account: {escape(snap.error or "no broker")}</p>')
        else:
            parts.append(self._tiles(snap, now))
            parts.append(self._stops_not_placed(snap, now))
            parts.append("<h2>Positions</h2>")
            trade = self.trading is not None
            parts.append(
                _positions(snap, trade) if snap.positions else _empty("No open positions.")
            )
            if snap.open_orders:
                parts.append("<h2>Open orders</h2>")
                parts.append(_orders(snap.open_orders, "/", _changeable(snap) if trade else {}))
        parts.append(self._expiries())
        waiting = self._waiting(now)
        if waiting:
            parts.append(
                f'<p class="flash"><a href="/inbox">{_count(waiting, "ticket")} waiting for '
                "you</a></p>"
            )
        month = trade_results(self.journal, since=now - timedelta(days=30)).summary
        rate = f", {month.win_rate:.0f}% won" if month.win_rate is not None else ""
        parts.append(
            f'<p class="muted">Last 30 days: {_count(month.trades, "closed trade")}{rate}, P&amp;L '
            f'{_signed(month.pnl)}. <a href="/report">Results</a></p>'
        )
        return "Desk", "\n".join(parts)

    def _stops_not_placed(self, snap: Snapshot, now: datetime) -> str:
        """A warning for each crypto buy whose stop-loss the gate couldn't place, while the
        coins are still held with no stop."""
        held = {p.instrument.symbol for p in snap.positions if p.quantity > 0}
        stopped = {
            o.intent.instrument.symbol
            for o in snap.open_orders
            if o.intent.side is Side.SELL and o.intent.stop_price is not None
        }
        latest: dict[str, JournalEvent] = {}
        for e in self.journal.events(kind="protective_stop", since=now - timedelta(days=30)):
            latest[e.order_id or ""] = e
        out = []
        for e in latest.values():
            p = e.payload
            symbol = str(p.get("symbol", ""))
            if p.get("state") != "failed" or symbol not in held or symbol in stopped:
                continue
            error = shorten(redact(str(p.get("error") or "no reason given")), 200)
            page = f"/symbol?s={quote(symbol)}&amp;exit=stop#exit"
            out.append(
                f'<div class="card confirm" role="alert"><p><strong>{escape(symbol)} has no '
                f"stop.</strong> Its buy filled, but its stop-loss (a stop-limit sell, stop "
                f"{escape(str(p.get('stop_price')))}, limit {escape(str(p.get('limit_price')))}) "
                f"wasn't placed: {escape(error)}</p>"
                f'<a class="btn" href="{page}">Add stop</a></div>'
            )
        return "".join(out)

    def _expiries(self) -> str:
        """Options exercised, assigned or expired in the last week, newest first ("" when
        none): what moved shares and cash without an order of yours."""
        since = self.journal.clock() - timedelta(days=EXPIRY_DAYS)
        events = sorted(
            (e for kind in EXPIRY_EVENTS for e in self.journal.events(kind=kind, since=since)),
            key=lambda e: e.id,
            reverse=True,
        )[:EXPIRY_ROWS]
        if not events:
            return ""
        rows = []
        for e in events:
            p = e.payload
            cash = p.get("cash")
            moved = _signed(Decimal(str(cash))) if cash not in (None, "") else ""
            rows.append(
                [
                    _when(e.ts),
                    escape(str(p.get("message") or p.get("symbol") or e.kind)),
                    escape(moved),
                ]
            )
        return (
            "<h2>At expiry</h2>"
            + _table(["When", "What happened", "Cash"], rows, num=(2,))
            + '<p class="muted">Options held past the close on their expiry day are exercised '
            "or assigned when a cent or more in the money, and expire worthless otherwise. "
            '<a href="/journal">Journal</a></p>'
        )

    def _tiles(self, snap: Snapshot, now: datetime) -> str:
        a = snap.account
        assert a is not None
        snaps = self.journal.events(
            kind="equity_snapshot", account_ref=a.account_ref, newest_first=True, limit=120
        )
        curve = [Decimal(str(e.payload["equity"])) for e in reversed(snaps)] + [a.equity]
        day = _today_tile(a, snaps, now)
        risk, bare = _open_risk(snap)
        risk_note = (
            f'<span class="bad">{bare} without a stop</span>'
            if bare
            else (f"{risk / a.equity:.2%} of equity at the stops" if a.equity else "")
        )
        return (
            '<div class="tiles">'
            + _tile(
                f"Equity · {escape(a.account_ref)}",
                _money(a.equity),
                sparkline(curve) if len(curve) > 2 else "",
            )
            + day
            + _tile("Open risk", _money(risk), risk_note)
            + _tile("Buying power", _money(a.buying_power), f"cash {_money(a.cash)}")
            + "</div>"
        )

    def _symbol(self, query: dict[str, str]) -> tuple[str, str]:
        symbol = query.get("s", "").strip().upper()
        if not SYMBOL.match(symbol):
            return "Symbols", (
                '<form method="get" action="/symbol" class="search wide"><input name="s" '
                'placeholder="Symbol, such as NVDA" maxlength="10" required autofocus>'
                '<button class="primary">Open</button></form>'
            )
        span = query.get("range", "").strip().upper()
        span = span if span in SPANS else DEFAULT_SPAN
        data = self.symbol_data(symbol, span) if self.symbol_data else SymbolData(error="no data")
        snap = self.snapshot()
        position = next((p for p in snap.positions if p.instrument.symbol == symbol), None)
        orders = [o for o in snap.open_orders if o.intent.instrument.symbol == symbol]
        # with its option contracts' orders, for the table
        listed = [o for o in snap.open_orders if underlying_of(o.intent.instrument) == symbol]
        parts = []
        draft = None
        token = query.get("review", "")[:40]
        if token and self.trading is not None:
            with self._drafts_lock:
                draft = self._drafts.get(token)
            if draft is not None and draft.symbol == symbol:
                parts.append(_review_card(token, draft, f"/symbol?s={symbol}"))
            else:
                draft = None
                parts.append(
                    '<p class="flash">That review is gone (placed, discarded or old). Fill the '
                    "order in again.</p>"
                )
        bars = list(data.bars)
        last = _quote_price(data.quote)
        if last is None and bars:
            last = bars[-1].close
        prev = data.prev_close
        if prev is None and not data.intraday and len(bars) >= 2 and last is not None:
            prev = bars[-2].close if bars[-1].close == last else bars[-1].close
        if last is not None:
            # kept current by the script while the tab shows (GET /symbol/poll)
            live = f' data-quote="{escape(symbol)}"' if self.live_quote is not None else ""
            parts.append(f'<div class="quote"{live}>{_quote_inner(last, prev, data.quote)}</div>')
        if data.error and last is None and not bars:
            parts.append(_empty(data.error))
        elif data.error:
            parts.append(f'<p class="muted">{escape(data.error)}</p>')
        levels: list[tuple[str, Decimal]] = []
        if position is not None:
            levels.append(("avg cost", position.avg_price))
        for o in orders:
            if o.intent.stop_price is not None:
                levels.append(("stop", o.intent.stop_price))
            elif o.intent.limit_price is not None:
                levels.append((f"{o.intent.side.value} limit", o.intent.limit_price))
        if bars or data.note:
            parts.append(_span_picker(symbol, span))
        if data.note:
            parts.append(f'<p class="muted">{escape(data.note)}</p>')
        if bars:
            if data.intraday:
                dates = [b.ts.astimezone(MARKET_TZ) for b in bars]
                stamp = "%H:%M" if span == "1D" else "%b %d"
                labels = [d.strftime("%b %d %H:%M") for d in dates]
            else:
                dates, stamp = [b.ts for b in bars], None
                labels = [_day_label(d) for d in dates]
            chart = responsive_chart(
                dates,
                [b.close for b in bars],
                levels[:5],
                stamp=stamp,
                labels=labels,
                name=f"{symbol} price chart, {span}",
            )
            parts.append(f'<div class="card chartbox">{chart}</div>')
        if self.chat is not None:
            ask = (
                f"What's your read on {symbol} right now? Look at the chart, my position and "
                "my open orders."
            )
            parts.append(
                '<form method="post" action="/chat/send" class="askform">'
                f'<input type="hidden" name="back" value="/symbol?s={symbol}">'
                f'<input type="hidden" name="text" value="{escape(ask)}">'
                f'<button class="primary">Ask the agent about {symbol}</button></form>'
            )
        if self.backtest is not None:
            parts.append(f'<p><a href="/backtest?s={symbol}">Backtest {symbol}</a></p>')
        trading = self.trading if snap.account is not None else None
        asset = resolve_instrument(symbol).asset_class
        stock = asset is AssetClass.EQUITY
        # crypto's stop-limit gap, from risk.toml: the ticket and the stop form say it
        pct = None
        if trading is not None and asset is AssetClass.CRYPTO:
            pct = trading.crypto_stop_limit_pct()
        tradable = stock or pct is not None
        if trading is not None and tradable:
            typed = draft.form if draft is not None and draft.kind == "order" else {}
            parts.append(_trade_form(symbol, typed, pct))
        parts.append("<h2>Position</h2>")
        if position is None:
            parts.append(_empty(f"You don't hold {symbol}."))
        else:
            parts.append(
                _positions(
                    Snapshot(snap.account, [position], snap.quotes, orders),
                    trading is not None,
                    add_stop=False,  # the Add stop and Add target links below
                )
            )
            if query.get("confirm") == "close" and self.close is not None:
                exit_side = Side.SELL if position.quantity > 0 else Side.BUY
                n = sum(1 for o in orders if o.intent.side == exit_side)
                also = f" and cancels its {n} exit order{'s' * (n != 1)} first" if n else ""
                side = "Sell" if position.quantity > 0 else "Buy back"
                parts.append(
                    f'<div class="card confirm"><p><strong>{side} all '
                    f"{abs(position.quantity).normalize():f} {symbol} at market?</strong> This "
                    f"runs every risk check{also}. If the checks block the order, the "
                    "position stays open.</p>"
                    '<form method="post" action="/positions/close" class="inline">'
                    f'<input type="hidden" name="symbol" value="{symbol}">'
                    f"{_REAL_MONEY if is_live_ref(position.account_ref) else ''}"
                    f'<button class="danger">Yes, close {symbol}</button></form> '
                    f'<a href="/symbol?s={symbol}">Keep it</a></div>'
                )
            if trading is not None and position.quantity > 0 and tradable:
                parts.append(self._exit_part(symbol, position, snap, query, draft, pct))
        if listed:
            parts.append("<h2>Open orders</h2>")
            changes = _changeable(snap) if trading is not None else {}
            parts.append(_orders(listed, f"/symbol?s={symbol}", changes))
        if trading is not None and stock:
            parts.append(self._options_part(symbol, snap, query, draft))
        mentions = self.journal.events(
            symbol=symbol, exclude_kinds=sorted(QUIET_KINDS), newest_first=True, limit=16
        )
        parts.append("<h2>History</h2>")
        if mentions:
            parts.append(self._event_table(mentions[:15]))
            if len(mentions) > 15:
                parts.append(
                    f'<p><a href="/journal?symbol={quote(symbol)}">Everything about {symbol} '
                    "in the journal</a></p>"
                )
        else:
            parts.append(_empty(f"Nothing in the journal about {symbol} yet."))
        return symbol, "\n".join(parts)

    def _exit_part(
        self,
        symbol: str,
        position: Position,
        snap: Snapshot,
        query: dict[str, str],
        draft: Draft | None,
        crypto_pct: Decimal | None = None,
    ) -> str:
        """Add stop / Add target for a long position without one, and the form for a new or
        changed stop or target (from those links, Change on an open order, or a review).
        `crypto_pct`: for coins, how far below its stop a stop-limit's limit goes."""
        exits = _exit_orders(snap, symbol)
        has = {"stop": _STOPS, "target": (OrderType.LIMIT,)}
        links = [
            f'<a class="btn" href="/symbol?s={quote(symbol)}&amp;exit={what}#exit">Add {what}</a>'
            for what, kinds in has.items()
            # a target would have to cancel the stop for its shares; that is never offered
            if not any(o.intent.order_type in (*kinds, *_STOPS) for o in exits)
        ]
        typed: dict[str, str] = {}
        if draft is not None and draft.kind == "exit":
            typed = draft.form
        what = typed.get("what") or query.get("exit", "")
        out = f'<p class="exits">{" ".join(links)}</p>' if links else ""
        if what not in has:
            return out
        order_id = typed.get("order") if typed else query.get("order", "")
        old = next((o for o in exits if o.order_id == order_id), None)
        quantity = _remaining(old) if old is not None else _exit_quantity(position)
        return out + _exit_card(symbol, what, old, quantity, typed, crypto_pct)

    def _options_part(
        self, symbol: str, snap: Snapshot, query: dict[str, str], draft: Draft | None
    ) -> str:
        """Option contracts held on this stock, with Close and Roll, an option ticket, and a
        small chain when options are on and the feed serves chains."""
        assert self.trading is not None
        held = [
            p
            for p in snap.positions
            if p.instrument.option is not None and p.instrument.option.underlying == symbol
        ]
        view = self.trading.options(symbol)
        if not held and not view.enabled:
            return ""
        parts = ['<h2 id="options">Options</h2>']
        if held:
            parts.append(_held_options(symbol, held, snap.quotes))
        typed: dict[str, str] = {}
        roll = False
        if draft is not None and draft.kind == "option":
            typed = draft.form
            roll = typed.get("roll") == "1"
        else:
            typed, roll = self._option_choice(symbol, held, snap, view, query)
        if typed:
            parts.append(_option_ticket(symbol, {**typed, "roll": "1" if roll else ""}, roll))
        if view.note:
            parts.append(f'<p class="muted">{escape(view.note)}</p>')
        if view.expiries:
            parts.append(_chain(symbol, view))
        return "\n".join(parts)

    @staticmethod
    def _option_choice(
        symbol: str,
        held: Sequence[Position],
        snap: Snapshot,
        view: OptionsView,
        query: dict[str, str],
    ) -> tuple[dict[str, str], bool]:
        """The option ticket a Close, Roll, Buy or Sell link asks for, filled in: a held
        contract closes in full at the middle of its bid and ask."""
        contract = query.get("opt", "").strip().upper()
        act = query.get("act", "")
        if not is_option_symbol(contract) or act not in ("close", "roll", "buy", "sell"):
            return {}, False
        if underlying_of(resolve_instrument(contract)) != symbol:
            return {}, False
        position = next((p for p in held if p.instrument.symbol == contract), None)
        if act in ("close", "roll"):
            if position is None:
                return {}, False
            side = "sell" if position.quantity > 0 else "buy"
            mid = _mid(snap.quotes.get(contract))
            count = f"{abs(position.quantity).normalize():f}"
        else:
            side, count = act, "1"
            listed = [
                q
                for _, rows in view.expiries
                for r in rows
                for q in (r.call, r.put)
                if q is not None and q.instrument.symbol == contract
            ]
            mid = _mid(listed[0]) if listed else _mid(snap.quotes.get(contract))
        typed = {
            "contract": contract,
            "side": side,
            "contracts": count,
            "limit_price": "" if mid is None else f"{mid:f}",
        }
        return typed, act == "roll"

    def _onboarding(self, snap: Snapshot) -> list[Step]:
        """The first-run steps, each done or not from the real state: the broker, the
        model, the checks, risk limits, a first trade idea and a first decision."""
        mode = self.broker_mode() if self.broker_mode is not None else None
        account = snap.account
        sim = account is not None and account.account_ref.split(":", 1)[0] == "paper"
        if account is None:
            broker = Step(
                "Connect a paper account",
                False,
                f"No account yet: {escape(snap.error or 'no broker')}. Add Alpaca paper keys with "
                "<code>opentrader connect alpaca:paper</code>, then start the UI with "
                "<code>--broker alpaca:paper</code>.",
            )
        elif mode == "live" or is_live_ref(account.account_ref):
            broker = Step(
                "Connect a paper account",
                False,
                "This desk runs a real-money account. Practise on paper first: start the UI with "
                "a paper broker, such as <code>--broker alpaca:paper</code>.",
            )
        else:
            note = (
                "You're on the built-in simulator. For real prices, add Alpaca paper keys with "
                "<code>opentrader connect alpaca:paper</code> and start with "
                "<code>--broker alpaca:paper</code>."
                if sim
                else f"Trading on {escape(account.account_ref)}, with paper money."
            )
            broker = Step("Connect a paper account", True, note)
        model = None
        if self.chat is not None:
            state = self.chat.state()
            model = state.uses or state.model
        key = missing_key(model)
        if self.chat is None:
            ai = Step("Pick a model", False, "The chat is off in this UI.")
        elif key:
            ai = Step(
                "Pick a model",
                False,
                f"{escape(model or '')} needs <code>{escape(key)}</code> set before starting "
                "the UI, or pick a local model in the chat's model menu, such as "
                "<code>ollama:qwen3.5</code>.",
            )
        else:
            local = (model or "").startswith("ollama:")
            tip = (
                " Local models need a bigger context window: start Ollama with "
                "<code>OLLAMA_CONTEXT_LENGTH=32768 ollama serve</code>."
                if local
                else ""
            )
            ai = Step("Pick a model", True, f"The chat uses {escape(model or '')}.{tip}")
        runs = self.journal.events(kind="doctor_run", newest_first=True, limit=1)
        ok = bool(runs) and not runs[0].payload.get("problems")
        checks = Step(
            "Check the setup",
            ok,
            "The last check found no problems."
            if ok
            else 'Run the checks in <a href="/settings/doctor">Settings → Doctor</a>: the '
            "broker, market data, keychain, journal and risk file, with real calls.",
        )
        risk = self._risk_step()
        idea = Step(
            "Ask for a first trade idea",
            bool(self.journal.count("proposal")),
            "Ask the agent for a plan. It looks at the chart, sizes the trade to your limits "
            "and proposes an order, which waits for you.",
            ask="Make a swing trade plan for AAPL with an entry, a stop-loss and a target, "
            "sized to my risk limits."
            if self.chat is not None
            else "",
        )
        decided = (
            any(
                not str(e.payload.get("approval", {}).get("approved_by", "")).startswith("rule:")
                for e in self.journal.events(kind="approval")
            )
            or any(e.payload.get("by") != "system" for e in self.journal.events(kind="decline"))
            or any(
                e.payload.get("status") == "declined"
                for e in self.journal.events(kind="inbox_resolved")
            )
        )
        decide = Step(
            "Approve or decline it",
            decided,
            "Nothing is placed without you. Each order shows its risk checks first: Approve "
            'places it on paper, Decline drops it. Tickets from signals wait in the <a href="'
            '/inbox">Inbox</a>.',
        )
        return [broker, ai, checks, risk, idea, decide]

    def _risk_step(self) -> Step:
        """Done once risk.toml holds limits the risk checks accept. A file that's empty or
        that they refuse doesn't count, and a broken one never breaks the page."""
        review = (
            '. Every order is checked against them: <a href="/settings/risk">review them in '
            "Settings → Risk limits</a>."
        )
        path = self.risk_path
        if path is not None and path.is_file():
            try:
                saved = riskfile.read_file(path)
                RiskLimits.from_mapping(saved)
            except Exception as exc:  # noqa: BLE001 - shown to the user, the page still works
                return Step(
                    "Set your risk limits",
                    False,
                    f"Can't read risk.toml ({escape(_mask(str(exc)))}), so every order is "
                    'refused until it\'s fixed: <a href="/settings/risk">fix it in Settings → '
                    "Risk limits</a>.",
                )
            if saved:
                return Step(
                    "Set your risk limits", True, "Your limits are saved in risk.toml" + review
                )
        try:
            limits = self.limits()
        except Exception:  # noqa: BLE001 - the defaults just aren't listed
            limits = {}
        shown = ", ".join(
            f"{k.replace('_', ' ')} {limits[k]}"
            for k in ("max_order_notional", "max_position_pct", "max_daily_loss_pct")
            if k in limits
        )
        return Step(
            "Set your risk limits",
            False,
            "You're on the defaults" + (f" ({escape(shown)})" if shown else "") + review,
        )

    def _kit_card(self) -> str:
        """The Desk's starter kit line, whatever became of the Get started card: pick one, or
        what's left for yours. Gone once the kit is ready or the card is hidden."""
        panel = self.kits
        if panel is None or self.journal.count("kit_card_hidden"):
            return ""
        try:
            found = list(panel.kits())
            chosen = panel.chosen()
            kit = next((k for k in found if k.name == chosen), None)
            items = [i for i in panel.checklist(kit) if not i.optional] if kit else []
        except Exception:  # noqa: BLE001 - Get started says what's wrong
            return ""
        if not found:
            return ""
        if kit is None:
            text = (
                f"<strong>Starter kits</strong> <span class=muted>{len(found)} ready-made desks: "
                f"{escape(', '.join(k.title for k in found))}.</span> "
                '<a class="btn" href="/start">Pick one</a>'
            )
        else:
            done = sum(1 for i in items if i.done)
            if done == len(items):
                return ""
            todo = next(i.title for i in items if not i.done)
            text = (
                f"<strong>Starter kit: {escape(kit.title)}</strong> <span class=muted>{done} of "
                f"{len(items)} ready. Next: {escape(todo)}.</span> "
                '<a class="btn" href="/start">Continue</a>'
            )
        return (
            f'<div class="card started">{text}<form method="post" action="/start/kit/hide">'
            "<button>Hide</button></form></div>"
        )

    def _kit_section(self) -> str:
        """The starter kit in use and its readiness checklist, or the kits to pick from."""
        panel = self.kits
        if panel is None:
            return ""
        try:
            found = list(panel.kits())
            chosen = panel.chosen()
            kit = next((k for k in found if k.name == chosen), None)
            items = list(panel.checklist(kit)) if kit is not None else []
        except Exception as exc:  # noqa: BLE001 - the rest of the page still works
            return f'<p class="bad">Starter kits can\'t be read: {escape(_mask(str(exc)))}</p>'
        out = []
        if kit is not None:
            needed = [i for i in items if not i.optional]
            done = sum(1 for i in needed if i.done)
            rows = "".join(
                f'<li class="{"good" if i.done else ""}"><strong>{escape(i.title)}</strong>'
                + (" <span class=muted>(optional)</span>" if i.optional and not i.done else "")
                + (" · Done" if i.done else f": {_code(i.how)}")
                + "</li>"
                for i in items
            )
            out.append(
                f'<div class="card"><p><strong>Starter kit: {escape(kit.title)}</strong></p>'
                f"<p>{escape(kit.summary)}</p>"
                f'<p class="muted">{done} of {len(needed)} ready.</p>'
                f'<ul class="plist">{rows}</ul></div>'
            )
        others = [k for k in found if kit is None or k.name != kit.name]
        if not others:
            return "".join(out)
        cards = []
        for k in others:
            button = (
                '<form method="post" action="/start/kit">'
                f'<input type="hidden" name="kit" value="{escape(k.name)}">'
                '<button class="primary">Use this kit</button></form>'
                if panel.use is not None
                else f"<p><code>opentrader kits use {escape(k.name)}</code></p>"
            )
            cards.append(
                f'<div class="card"><strong>{escape(k.title)}</strong>'
                f"<p>{escape(k.summary)}</p>{button}</div>"
            )
        head = (
            "<h2>Pick a starter kit</h2><p class=muted>A desk for one way of trading. It sets "
            "the account, playbook and automations; it never changes your risk limits, keys "
            "or live trading.</p>"
            if kit is None
            else "<details><summary>Another starter kit</summary>"
        )
        tail = "" if kit is None else "</details>"
        out.append(head + f'<div class="mgrid">{"".join(cards)}</div>' + tail)
        return "".join(out)

    def _post_kit(self, form: dict[str, str]) -> tuple[str, str]:
        if self.kits is None or self.kits.use is None:
            return "/start", "This UI can't set up a starter kit; use opentrader kits use NAME."
        name = form.get("kit", "")[:64]
        try:
            said = list(self.kits.use(name))
        except ValueError as exc:
            return "/start", f"Not set up: {exc}."
        said = said[1:]  # the first line is the kit's summary, already on the page
        return "/start", (
            " ".join(f"{s[0].upper()}{s[1:]}." for s in said if s)
            + " Restart opentrader ui to trade on the kit's account."
        )

    def _start_page(self, query: dict[str, str]) -> tuple[str, str]:
        steps = self._onboarding(self.snapshot())
        done = sum(1 for st in steps if st.done)
        items = []
        for n, st in enumerate(steps, 1):
            mark = '<span class="good">Done</span>' if st.done else f"Step {n}"
            ask = (
                '<form method="post" action="/chat/send" class="askform">'
                '<input type="hidden" name="back" value="/start">'
                f'<input type="hidden" name="text" value="{escape(st.ask)}">'
                '<button class="primary">Ask the agent</button></form>'
                if st.ask and not st.done
                else ""
            )
            cls = "card step done" if st.done else "card step"
            items.append(
                f'<li class="{cls}"><p><strong>{escape(st.title)}</strong> '
                f'<span class="muted">· {mark}</span></p><p>{st.detail}</p>{ask}</li>'
            )
        parts = [
            self._kit_section(),
            f'<p class="muted">{done} of {len(steps)} done. Paper money only, until you choose '
            "otherwise.</p>",
            f'<ol class="steps">{"".join(items)}</ol>',
            "<h2>Then</h2><ul>"
            "<li>Pick a playbook or a team in the chat's model menu: a persona with tighter "
            "limits, or a lead trader with specialists.</li>"
            '<li>Send trade calls from TradingView, Telegram or Discord in <a href="'
            '/settings/automation">Settings → Signal sources</a>; they wait in the Inbox.</li>'
            '<li>Test an idea on history in <a href="/backtest">Backtest</a>.</li>'
            '<li>Get alerts and a morning brief in <a href="/settings/notify">Settings → '
            "Notifications</a>.</li></ul>",
        ]
        if not self.journal.count("onboarding_hidden") and done < len(steps):
            parts.append(
                '<form method="post" action="/start/hide"><button>Hide this from the Desk'
                "</button></form>"
            )
        return "Get started", "\n".join(parts)
