"""The inbox, signals, activity and chats pages."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from html import escape
from typing import Any
from urllib.parse import quote

from ...core.models import (
    AssetClass,
    Instrument,
    OrderIntent,
    Side,
)
from ...core.paths import strategy_home
from ...governance.calendar import MARKET_TZ
from ...governance.live import is_live_ref
from ...triggers.fates import Idea, ideas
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
    _price,
    _when,
    _wrong_side,
)
from .forms import _card_body, _coins, _review_card, _shares
from .html import _NO_SIGNALS, _ORDERS_ELSEWHERE
from .parts import _NOTIFY_CARD, _REAL_MONEY, _back_field, _empty, _symbol_link, _table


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
            text += " The loop isn't running: start it on Sources and loop."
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
                "<code>opentrader run</code> in a terminal to turn signals into orders for you "
                "to approve. "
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
                f"each signal to the agent and puts its orders in Signals for you.{last}</span>"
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
                "sources and puts the agent's orders in Signals for you. Nothing logged yet. "
                f"{_ORDERS_ELSEWHERE}</div>"
            ) + hint
        lines = "\n".join(state.lines[-200:])
        zone = '<p class="muted">Times below are New York time.</p>'
        return (
            "Sources and loop",
            head + hint + zone + f'<pre class="console">{escape(lines)}</pre>',
        )

    def _signals(self, query: dict[str, str]) -> tuple[str, str]:
        """Every idea that came into this strategy, in one list: what waits for you on top
        (tickets to approve, change or reject, and order-ticket reviews), then what became of
        the rest, each with its fate in one sentence. `show`: today (the default), all, or
        skipped."""
        now = datetime.now(UTC)
        show = query.get("show", "")
        show = show if show in ("all", "skipped") else ""
        found = ideas(self.journal, now)
        reviews = self.open_reviews(now) if self.trading is not None else []
        pending = [(idea, t) for idea in found for t in idea.waiting]
        # real money first, then the soonest to expire: each approved on its own
        pending.sort(key=lambda p: (not is_live_ref(p[1].intent.account_ref), p[1].expires_at))
        today = now.astimezone(MARKET_TZ).date()
        earlier = [i for i in found if not i.waiting and i.at.astimezone(MARKET_TZ).date() == today]
        skipped = [i for i in found if i.fate == "skipped"]
        n = len(pending) + len(reviews)
        chips = (
            ("", f"Waiting for you {n}"),
            ("all", f"Everything {len(found)}"),
            ("skipped", f"Skipped {len(skipped)}"),
        )
        parts = [
            '<nav class="chips" aria-label="Show">'
            + "".join(
                f'<a href="/signals{"?show=" + key if key else ""}"'
                f"{' aria-current=page' if key == show else ''}>{escape(label)}</a>"
                for key, label in chips
            )
            + "</nav>"
        ]
        if show != "skipped":
            if reviews:
                parts.append("<h2>From the order ticket</h2>")
                parts.extend(_review_card(token, d, "/signals", now) for token, d in reviews)
                if pending:
                    parts.append("<h2>From signals and jobs</h2>")
            parts.extend(self._ticket_card(t, now, idea) for idea, t in pending)
            if not pending and not reviews:
                parts.append(
                    _empty(
                        "Nothing waits for you. When a signal or a job's agent proposes an "
                        "order, it waits here for you to approve, change or reject it. Orders "
                        "you review on a symbol's order ticket wait here too, for 15 minutes."
                    )
                )
            if pending:
                parts.append(
                    '<p class="muted">Approving checks every guardrail again on fresh prices, '
                    "and refuses when the price moved more than 2% since the ticket. There is "
                    "no Approve all: each one is approved on its own.</p>"
                )
        working = [i for i in found if i.fate == "working"]
        if working and show != "skipped":
            parts.append("<h2>With the agent</h2>")
            parts.append(self._idea_table(working, now))
        listed, head = {
            "": ([i for i in earlier if i.fate != "working"], "Earlier today"),
            "all": ([i for i in found if i.fate != "working"], "Everything"),
            "skipped": (skipped, "Skipped"),
        }[show]
        if listed:
            parts.append(f"<h2>{head}</h2>")
            parts.append(self._idea_table(listed, now))
        elif show == "skipped":
            parts.append(_empty("Nothing skipped. Every idea the agent passed on shows here."))
        elif not found and not reviews:
            parts.append(_NO_SIGNALS)
        parts.append(self._idea_form())
        parts.append(_NOTIFY_CARD)
        return "Signals", "\n".join(parts)

    def _idea_table(self, listed: Sequence[Idea], now: datetime) -> str:
        """Ideas as rows: when, where from, what it said, and its fate."""
        rows = []
        for idea in listed:
            retry = ""
            if idea.retry:
                retry = (
                    '<form method="post" action="/signals/retry" class="inline">'
                    f'<input type="hidden" name="signal" value="{escape(idea.signal_id or "")}">'
                    '<button class="small" title="Hand it to the agent again">Retry</button>'
                    "</form>"
                )
            reason = idea.reason
            if idea.fate == "working":
                inst = idea.instrument
                refused = self._refused_kind(inst) if inst is not None else None
                if refused:
                    reason += f" {refused}."
                if self.runner is not None and not self.runner.state().running:
                    reason += " The signal loop isn't running: start it on Sources and loop."
            fate = (
                f'<span class="fate {idea.fate}">{escape(idea.words)}</span> '
                f"{_clipped(reason, 120)}"
            )
            call = escape(idea.call)
            if idea.instrument is not None:
                symbol = escape(idea.instrument.symbol)
                call = call.replace(symbol, _symbol_link(idea.instrument.symbol), 1)
            who = f" · {escape(idea.author)}" if idea.author else ""
            rows.append([_when(idea.at), escape(idea.source) + who, call, fate, retry])
        return _table(["When", "From", "Idea", "What happened", ""], rows)

    def _idea_form(self) -> str:
        return """
<details class="idea"><summary>Hand the agent a trade idea</summary>
<form method="post" action="/signals/new" class="grid">
  <label>Symbol <input name="symbol" required maxlength="21"
    placeholder="AAPL or BTC/USD"
    title="A stock, a coin pair such as BTC/USD, or an option such as AAPL261120C00190000"></label>
  <label>Side <select name="side"><option>buy</option><option>sell</option></select></label>
  <label>Entry <input name="entry" inputmode="decimal"></label>
  <label>Stop <input name="stop" inputmode="decimal"></label>
  <label>Targets <input name="targets" placeholder="230 240"></label>
  <label>Note <input name="note" maxlength="500"></label>
  <button>Hand it over</button>
</form>
<p class="muted">The agent looks at it like any signal: what it proposes waits here for you.</p>
</details>"""

    def _ticket_card(self, item: InboxItem, now: datetime, idea: Idea | None = None) -> str:
        """A ticket waiting for you, as the chat shows tickets: price, cost, what it risks
        (also as a share of the equity last recorded) and the risk checks it passed; where
        it came from; then Approve, Change and Reject. Read from the journal only, so a slow
        broker can't hold up the page."""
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
        left = max(int((item.expires_at - now).total_seconds() // 60), 0)
        expires = f"{left // 60}h {left % 60:02d}m" if left >= 60 else f"{left}m"
        ticket = escape(item.ticket_id)
        banner = (
            f'<div class="live">LIVE: real money in {escape(i.account_ref)}</div>' if live else ""
        )
        source = escape(idea.source if idea is not None else item.origin)
        if idea is not None and idea.author:
            source += f" · {escape(idea.author)}"
        said = ""
        if idea is not None and idea.signal_id:
            text = idea.text or idea.call
            said = f' · <span class="said">"{escape(shorten(text, 120))}"</span>'
        when = _when(idea.at if idea is not None else item.created_at)
        return f"""
<div class="tk inboxcard{" live-card" if live else ""}">{banner}
  <div class="muted from">{when} · {source}{said} · expires in {expires}</div>
  {_card_body(card)}
  <div class="acts">
  <form method="post" action="/inbox/approve" class="inline">
    <input type="hidden" name="ticket" value="{ticket}">{_REAL_MONEY if live else ""}
    <button class="primary">Approve</button>
  </form>
  {_change_form(item)}
  <form method="post" action="/inbox/decline" class="inline">
    <input type="hidden" name="ticket" value="{ticket}"><button>Reject</button>
  </form></div>
</div>"""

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


def _change_form(item: InboxItem) -> str:
    """Change on a waiting ticket: its quantity, its limit price and its stop-loss, as far as
    it has them. The changed order is checked again and waits as a new ticket."""
    i = item.intent
    if i.legs:
        return ""  # a spread changes as a whole, on the symbol page's order ticket
    step = (
        'inputmode="decimal"'
        if i.instrument.asset_class is AssetClass.CRYPTO
        else ('inputmode="numeric"')
    )
    fields = [
        f'<label>Quantity <input name="qty" value="{i.quantity.normalize():f}" {step} '
        'required maxlength="12"></label>'
    ]
    if i.limit_price is not None:
        fields.append(
            f'<label>Limit <input name="limit" value="{i.limit_price}" inputmode="decimal" '
            'required maxlength="12"></label>'
        )
    if i.side is Side.BUY and i.instrument.asset_class is not AssetClass.OPTION:
        stop = "" if i.stop_loss is None else f"{i.stop_loss}"
        fields.append(
            f'<label>Stop-loss <input name="stop" value="{stop}" inputmode="decimal" '
            'maxlength="12"></label>'
        )
    return (
        '<details class="change"><summary>Change</summary>'
        '<form method="post" action="/inbox/change" class="changes">'
        f'<input type="hidden" name="ticket" value="{escape(item.ticket_id)}">'
        f"{''.join(fields)}<button>Check the change</button></form>"
        '<p class="muted">The changed order goes through every check again and waits here '
        "as a new ticket for you to approve.</p></details>"
    )


def changed_intent(item: InboxItem, form: dict[str, str]) -> OrderIntent:
    """The ticket's order with the Change form's quantity, limit and stop-loss. Raises
    ValueError saying what is wrong."""
    i = item.intent
    if i.legs:
        raise ValueError("A spread can't be changed here.")
    if i.instrument.asset_class is AssetClass.CRYPTO:
        qty = _coins(form.get("qty"))
    else:
        qty = _shares(form.get("qty"), "Quantity")
    if qty is None:
        raise ValueError("Give a quantity.")
    changes: dict[str, Any] = {"quantity": qty}
    if i.limit_price is not None:
        limit = _price(form.get("limit"))
        if limit is None:
            raise ValueError("Give a limit price.")
        changes["limit_price"] = limit
    if i.side is Side.BUY and i.instrument.asset_class is not AssetClass.OPTION:
        stop = _price(form.get("stop"))
        price = changes.get("limit_price") or item.est_price
        if stop is not None and price is not None and stop >= price:
            raise ValueError(f"A buy's stop-loss goes below its price ({price}).")
        changes["stop_loss"] = stop
        if stop is None and i.stop_loss is not None:
            raise ValueError("Keep a stop-loss: a buy without one isn't changed here.")
    changed = replace(i, **changes)
    if changed == i:
        raise ValueError("Nothing changed.")
    return changed
