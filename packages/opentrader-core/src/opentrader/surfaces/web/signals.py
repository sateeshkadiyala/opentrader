"""The inbox, signals, activity and chats pages."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from html import escape
from urllib.parse import quote

from ...core.models import (
    AssetClass,
    Instrument,
    Side,
)
from ...core.paths import strategy_home
from ...core.serialize import instrument_from_json
from ...governance.calendar import MARKET_TZ
from ...governance.live import is_live_ref
from ...triggers.inbox import InboxItem
from ...triggers.signals import manual_signal, refused_kind, signal_instrument
from ..chat import (
    ChatSummary,
    order_card,
    shorten,
)
from .base import AppBase
from .common import (
    SIDEBAR_CHATS,
    Response,
    _back,
    _clipped,
    _link_ticket,
    _price,
    _when,
    _wrong_side,
)
from .forms import _card_body, _review_card
from .html import _NO_SIGNALS, _ORDERS_ELSEWHERE
from .parts import _NOTIFY_CARD, _REAL_MONEY, _back_field, _empty, _order_text, _symbol_link, _table


class SignalPages(AppBase):
    """The inbox, signals, activity of the signal loop, and the chats list."""

    def _retry_signal(self, signal_id: str) -> Response:
        """Put a signal the loop gave up on back in the queue, for the loop to handle again
        with every check. Refused for one that put a ticket in the inbox."""
        try:
            signal = self.signals.retry(signal_id, "web:local")
        except ValueError as exc:
            return _back("/signals", str(exc))
        what = f"{signal.side.value if signal.side else 'idea'} {signal.instrument.symbol}"
        text = f"Queued {what} again. The signal loop hands it to the agent on its next pass."
        if self.runner is not None and not self.runner.state().running:
            text += " The loop isn't running: start it on Activity."
        return _back("/signals", text)

    def _new_signal(self, form: dict[str, str]) -> Response:
        try:
            symbol = signal_instrument(form.get("symbol", "")[:40]).symbol
        except ValueError as exc:
            return _back("/signals", str(exc))
        try:
            side = Side(form.get("side", "buy"))
            entry, stop = (_price(form.get(k)) for k in ("entry", "stop"))
            targets = tuple(
                p for t in form.get("targets", "").replace(",", " ").split() if (p := _price(t))
            )
        except ValueError as exc:
            return _back("/signals", str(exc))
        wrong = _wrong_side(side, entry, stop, targets)
        if wrong:
            return _back("/signals", wrong)
        signal = manual_signal(
            f"w-{uuid.uuid4().hex[:10]}",
            symbol,
            side,
            datetime.now(UTC),
            entry=entry,
            stop=stop,
            targets=targets[:5],
            note=form.get("note", "")[:500],
            source="web",
        )
        self.signals.submit(signal)
        refused = self._refused_kind(signal.instrument)
        return _back(
            "/signals",
            f"Queued {side.value} {symbol}. The signal loop hands it to the agent."
            + (f" {refused}." if refused else ""),
        )

    def _refused_kind(self, instrument: Instrument) -> str | None:
        """Why the risk checks will refuse any order for this kind of instrument, if they
        will: options or crypto left out of asset_classes in risk.toml."""
        if self.trading is None or instrument.asset_class is AssetClass.EQUITY:
            return None
        if self.trading.allows(instrument.asset_class):
            return None
        return refused_kind(instrument, frozenset())

    def _activity(self, query: dict[str, str]) -> tuple[str, str]:
        if self.runner is None:
            return "Sources and loop", (
                '<div class="empty">The signal loop is off in this UI (--no-signals). Run '
                "<code>opentrader run</code> in a terminal to turn signals into inbox tickets. "
                f"{_ORDERS_ELSEWHERE}</div>"
            )
        state = self.runner.state()
        if state.running:
            since = (
                state.started.astimezone(MARKET_TZ).strftime("%b %d %H:%M") if state.started else ""
            )
            failed = state.last_failure
            dot = "warn" if failed else "good"
            last = (
                f' <strong class="warn">The last pass failed: {escape(shorten(failed, 200))}'
                "</strong>"
                if failed
                else ""
            )
            head = (
                f'<div class="bar"><span><span class="dot {dot}"></span>The signal loop is '
                f"running (since {since} New York time). It reads your signal sources, hands "
                f"each signal to the agent and puts its orders in the inbox.{last}</span>"
                '<form method="post" action="/signals/stop" class="switch">'
                "<button>Stop the loop</button></form></div>"
            )
        else:
            head = (
                f'<div class="bar"><span><span class="dot muted"></span>The signal loop is '
                f"{escape(state.summary)}.</span>"
                '<form method="post" action="/signals/start" class="switch">'
                '<button class="primary">Start the loop</button></form></div>'
            )
        hint = ""
        if state.no_sources:
            where = escape(self.automation_path or str(strategy_home() / "automation.toml"))
            hint = (
                '<div class="card hint"><p><strong>No signal sources or jobs yet.</strong> The '
                'loop still handles ideas queued on <a href="/signals">Signals</a>, from '
                "<code>opentrader signal</code> and from TradingView alerts. To read trade calls "
                f"from a chat or run a daily review, add an entry to <code>{where}</code> and "
                'restart the loop:</p><pre>[[sources]]\nref = "telegram:main"\n'
                'chats = ["-1001234567890"]\n\n[[jobs]]\nname = "morning-review"\n'
                'at = "09:45"\nprompt = "Review my open positions."</pre>'
                '<p class="muted"><code>opentrader chats telegram:main</code> lists the chat ids '
                "a connector can read.</p></div>"
            )
        if not state.lines:
            # nothing logged yet: what this page is for
            return "Sources and loop", head + (
                '<div class="empty">This is the signal loop\'s log: each pass reads your signal '
                "sources and puts the agent's orders in the inbox. Nothing logged yet. "
                f"{_ORDERS_ELSEWHERE}</div>"
            ) + hint
        lines = "\n".join(state.lines[-200:])
        zone = '<p class="muted">Times below are New York time.</p>'
        return (
            "Sources and loop",
            head + hint + zone + f'<pre class="console">{escape(lines)}</pre>',
        )

    def _inbox(self, query: dict[str, str]) -> tuple[str, str]:
        now = datetime.now(UTC)
        items = self.inbox.items(now)
        pending = [i for i in items if i.status == "pending"]
        parts = [
            "<p>Approving checks every risk limit again on fresh prices, and refuses when the "
            "price moved more than 2% since the ticket.</p>"
        ]
        reviews = self.open_reviews(now) if self.trading is not None else []
        if reviews:
            parts.append("<h2>From the order ticket</h2>")
            parts.extend(_review_card(token, d, "/inbox", now) for token, d in reviews)
            if pending:
                parts.append("<h2>From signals and jobs</h2>")
        if not pending and not reviews:
            parts.append(
                _empty(
                    "Nothing waiting. Tickets from signals and jobs show up here, and so do "
                    "orders you review on a symbol's order ticket, for 15 minutes, until you "
                    "approve or discard them."
                )
            )
        for item in pending:
            parts.append(self._ticket_card(item, now))
        parts.append(_NOTIFY_CARD)
        done = [i for i in items if i.status != "pending"][-20:]
        if done:
            parts.append("<h2>Recent</h2>")
            parts.append(
                _table(
                    ["Ticket", "Order", "From", "Status"],
                    [
                        [
                            _link_ticket(i.ticket_id),
                            escape(_order_text(i)),
                            escape(i.origin),
                            escape(i.status + (f": {i.note}" if i.note else "")),
                        ]
                        for i in reversed(done)
                    ],
                )
            )
        return "Waiting for you", "\n".join(parts)

    def _ticket_card(self, item: InboxItem, now: datetime) -> str:
        """An inbox ticket as the chat shows tickets: price, cost, what it risks (also as a
        share of the equity last recorded) and the risk checks it passed, then Approve and
        Decline. Read from the journal only, so a slow broker can't hold up the inbox."""
        i = item.intent
        live = is_live_ref(i.account_ref)
        checks = self.journal.events(kind="risk_check", ticket_id=item.ticket_id, limit=1)
        equity_at = self.journal.events(
            kind="equity_snapshot", account_ref=i.account_ref, newest_first=True, limit=1
        )
        equity = None
        if equity_at:
            try:
                equity = Decimal(str(equity_at[0].payload["equity"]))
            except (KeyError, InvalidOperation):
                pass
        card = order_card(
            i,
            item.ticket_id,
            "live" if live else "paper",
            est_price=item.est_price,
            est_notional=item.est_notional,
            checks=len(checks[0].payload.get("checks") or []) if checks else None,
            equity=equity,
            playbook=item.playbook,
            review=item.review,
        )
        left = int((item.expires_at - now).total_seconds() // 60)
        expires = f"{left // 60}h {left % 60:02d}m" if left >= 60 else f"{left}m"
        ticket = escape(item.ticket_id)
        banner = (
            f'<div class="live">LIVE: real money in {escape(i.account_ref)}</div>' if live else ""
        )
        return f"""
<div class="tk inboxcard">{banner}{_card_body(card)}
  <div class="muted from">From {escape(item.origin)} · expires in {expires}</div>
  <div class="acts">
  <form method="post" action="/inbox/approve" class="inline">
    <input type="hidden" name="ticket" value="{ticket}">{_REAL_MONEY if live else ""}
    <button class="primary">Approve</button>
  </form>
  <form method="post" action="/inbox/decline" class="inline">
    <input type="hidden" name="ticket" value="{ticket}"><button>Decline</button>
  </form></div>
</div>"""

    def _signals(self, query: dict[str, str]) -> tuple[str, str]:
        handled = self.signals.handled()
        retryable = self.signals.retryable()
        retried = {e.payload["signal_id"] for e in self.journal.events(kind="signal_retry")}
        rows = []
        for e in self.journal.events(kind="signal", newest_first=True, limit=50):
            s = e.payload["signal"]
            done = handled.get(s["signal_id"])
            plan = " ".join(f"{k} {s[k]}" for k in ("entry", "stop") if s.get(k) is not None) + (
                f" targets {', '.join(map(str, s['targets']))}" if s.get("targets") else ""
            )
            sid = s["signal_id"]
            outcome = "waiting for the signal loop" + (" (retried)" if sid in retried else "")
            retry = ""
            if done:
                tickets = ", ".join(done.get("tickets") or [])
                outcome = f"tickets {tickets}" if tickets else str(done.get("outcome", ""))
                if sid in retryable:
                    outcome = f"Failed: {outcome}"
                    retry = (
                        '<form method="post" action="/signals/retry" class="inline">'
                        f'<input type="hidden" name="signal" value="{escape(sid)}">'
                        '<button class="small" title="Hand it to the agent again">Retry</button>'
                        "</form>"
                    )
            inst = instrument_from_json(s["instrument"])
            if not done:
                refused = self._refused_kind(inst)
                outcome += f". {refused}" if refused else ""
            rows.append(
                [
                    _when(e.ts),
                    escape(s.get("source", "")),
                    f"{escape(s.get('side') or 'idea')} {_symbol_link(inst.symbol)}",
                    escape(plan),
                    escape(s.get("author") or ""),
                    _clipped(outcome, 120),
                    retry,
                ]
            )
        form = """
<h2>Hand the agent a trade idea</h2>
<form method="post" action="/signals/new" class="grid">
  <label>Symbol <input name="symbol" required maxlength="21"
    placeholder="AAPL or BTC/USD"
    title="A stock, a coin pair such as BTC/USD, or an option such as AAPL261120C00190000"></label>
  <label>Side <select name="side"><option>buy</option><option>sell</option></select></label>
  <label>Entry <input name="entry" inputmode="decimal"></label>
  <label>Stop <input name="stop" inputmode="decimal"></label>
  <label>Targets <input name="targets" placeholder="230 240"></label>
  <label>Note <input name="note" maxlength="500"></label>
  <button>Queue signal</button>
</form>"""
        table = (
            _table(["When", "Source", "Call", "Plan", "Author", "Outcome", ""], rows)
            if rows
            else _NO_SIGNALS
        )
        return "All signals", form + "<h2>Recent signals</h2>" + table

    def _chats(self, query: dict[str, str]) -> tuple[str, str]:
        if self.chat is None:
            return "Chats", _empty("The chat is off in this UI.")
        chats = self.chat.chats(None)
        current = self.chat.state().chat_id
        parts = []
        doomed = next((c for c in chats if c.chat_id == query.get("delete")), None)
        if doomed is not None and doomed.chat_id != current:
            parts.append(
                f'<div class="card confirm"><p><strong>Delete "{escape(doomed.title)}"?</strong> '
                "The conversation is gone for good; orders and tickets from it stay in the "
                "journal.</p>"
                '<form method="post" action="/chat/delete" class="inline">'
                f"{_back_field('/chats')}"
                f'<input type="hidden" name="id" value="{escape(doomed.chat_id)}">'
                '<button class="danger">Yes, delete it</button></form> '
                '<a href="/chats">Keep it</a></div>'
            )
        if not chats:
            parts.append(_empty("No saved chats yet."))
            return "Chats", "\n".join(parts)

        def rows(group: Sequence[ChatSummary]) -> list[list[str]]:
            out = []
            for c in group:
                cid = escape(c.chat_id)
                opener = (
                    '<form method="post" action="/chat/open" class="inline">'
                    f'{_back_field("/chats")}<input type="hidden" name="id" value="{cid}">'
                    f'<button class="link" title="Open it">{escape(c.title)}</button></form>'
                )
                rename = (
                    '<form method="post" action="/chat/rename" class="inline rename">'
                    f'{_back_field("/chats")}<input type="hidden" name="id" value="{cid}">'
                    f'<input name="title" value="{escape(c.title)}" maxlength="80" required '
                    f'aria-label="New name for {escape(c.title)}">'
                    '<button class="small">Rename</button></form>'
                )
                delete = (
                    '<span class="muted">open now</span>'
                    if c.chat_id == current
                    else f'<a href="/chats?delete={quote(c.chat_id)}">Delete</a>'
                )
                out.append([opener, _when(c.updated), escape(c.model or ""), rename, delete])
            return out

        head = ["Chat", "Last used", "Model", "Name", ""]
        parts.append(
            "<p>The sidebar lists the newest 30. The open chat can't be deleted: "
            "start a new chat first.</p>"
        )
        parts.append(
            _table(head, rows(chats[:SIDEBAR_CHATS])).replace(
                '<td data-label=""><a href="/chats?delete=',
                '<td class="act" data-label=""><a href="/chats?delete=',
            )
        )
        if len(chats) > SIDEBAR_CHATS:
            parts.append(f'<h2 id="older">Older chats ({len(chats) - SIDEBAR_CHATS})</h2>')
            parts.append(
                _table(head, rows(chats[SIDEBAR_CHATS:])).replace(
                    '<td data-label=""><a href="/chats?delete=',
                    '<td class="act" data-label=""><a href="/chats?delete=',
                )
            )
        return "Chats", "\n".join(parts)
