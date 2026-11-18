"""Tickets and the morning brief, sent to the user's own chat.

With `[notify]` in automation.toml, `opentrader run` sends each new inbox ticket to the user's
private chat with their bot, with Approve and Decline buttons. Only a tap from that chat's own
user counts; anyone else's is ignored and journaled. Approving re-runs the risk checks on
fresh prices, exactly as `opentrader inbox approve` does, and refuses when the price moved too
far from what the ticket showed: the user approved one price, not whatever it is now.

Each step lands in the journal (`notice_sent`, `notice_closed`, `notice_refused`, and the
inbox's own events), so a restart neither sends a ticket twice nor loses a tap's outcome.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal

from ..core.models import Account, OrderIntent, Position, Quote
from ..core.options import describe_contract, multiplier
from ..core.paths import MAIN
from ..core.ports import Action, Notification, Notifier, Reply, ReplyChannel
from ..core.spreads import describe_intent, describe_legs, limit_words, risk_words
from ..governance.calendar import MARKET_TZ, MarketCalendar
from ..governance.live import is_live_ref
from ..journal import Journal, scoped
from ..journal.results import trade_results
from .inbox import Inbox, InboxItem

MAX_DRIFT = Decimal("0.02")  # a tap places the order only within 2% of the ticket's price
SEND_TRIES = 3

# (ticket, who approved) -> what happened, in a sentence the user reads in the chat
# place(item, by, live_ok=False): live_ok says the user confirmed a live (real-money) order
PlaceTicket = Callable[..., str]
# change(ticket, changed order, who changed it) -> what happened, in a sentence
ChangeTicket = Callable[[InboxItem, OrderIntent, str], str]


LIVE_NOTE = (
    "Real money: this is a live order. Approve it in the terminal "
    "(`opentrader inbox approve {ticket}`) or in Signals in the web UI with the Real money "
    "box ticked."
)
BRIEF_LIVE_NOTE = (
    "Real money: a live ticket is approved only in the terminal (`opentrader inbox approve "
    "<ticket>`) or in Signals in the web UI with the Real money box ticked."
)


def headline(strategy: str, live: bool) -> str:
    """How every notification starts: the strategy, then PAPER or LIVE, so it can never be
    misread on a lock screen. "Swing · PAPER", "Long term · LIVE · REAL MONEY"."""
    name = (strategy or MAIN).replace("-", " ").capitalize()
    return f"{name} · LIVE · REAL MONEY" if live else f"{name} · PAPER"


def headed(note: Notification, strategy: str, live: bool) -> Notification:
    """`note` with its title after the strategy and PAPER or LIVE."""
    if note.title.startswith(headline(strategy, False).removesuffix("PAPER")):
        return note  # headed already (a brief that knew its account better)
    return replace(note, title=f"{headline(strategy, live)} · {note.title}")


def ticket_ask(item: InboxItem) -> str:
    """The question a ticket asks, short enough for a lock screen: "Buy 10 MSFT, risk $108.
    Approve?" The risk is to the stop when there is one, else what the order costs."""
    i = item.intent
    qty = f"{i.quantity.normalize():f}"
    what = f"{i.side.value.capitalize()} {qty} {describe_intent(i)}"
    risk = ""
    if i.stop_loss is not None and item.est_price is not None and not i.legs:
        loss = abs(item.est_price - i.stop_loss) * i.quantity * multiplier(i.instrument)
        risk = f", risk ${loss:,.0f}" if loss >= 10 else f", risk ${loss:,.2f}"
    elif item.est_notional is not None:
        risk = f", about ${item.est_notional:,.0f}"
    return f"{what}{risk}. Approve?"


def ticket_notice(item: InboxItem, buttons: bool) -> Notification:
    """A ticket as a message: the question in the title, the order and why in the body.
    Its strategy and PAPER or LIVE go before the title when it is sent (`headed`)."""
    i = item.intent
    qty = f"{i.quantity.normalize():f}"
    how = limit_words(i) if i.limit_price is not None else i.order_type.value
    est = f", about ${item.est_notional:,.2f}" if item.est_notional is not None else ""
    lines = [f"{i.side.value.upper()} {qty} {describe_intent(i)} {how}{est}"]
    stops = [
        f"{name} {value}"
        for name, value in (("stop-loss", i.stop_loss), ("take-profit", i.take_profit))
        if value is not None
    ]
    if stops:
        lines.append(", ".join(stops))
    if i.legs:
        lines.append(f"Legs: {describe_legs(i)}")
        if risk_words(i):
            lines.append(f"At expiry: {risk_words(i)}")
    lines.append(f"From {item.origin}" + (f", {item.playbook} playbook" if item.playbook else ""))
    if i.rationale:
        lines.append(f"Why: {i.rationale}")
    if item.review is not None:
        lines.append(item.review.describe())
    expires = item.expires_at.astimezone(MARKET_TZ).strftime("%H:%M")
    lines.append(
        f"Ticket {item.ticket_id}, expires at {expires} New York time. "
        "Approving checks it again first."
    )
    if is_live_ref(i.account_ref):
        # a tap never places a live order (see tap_placer); say so before anyone tries
        lines.append(LIVE_NOTE.format(ticket=item.ticket_id))
    actions = (
        (
            Action("Approve", f"approve:{item.ticket_id}"),
            Action("Reject", f"reject:{item.ticket_id}"),
        )
        if buttons
        else ()
    )
    return Notification(ticket_ask(item), "\n".join(lines), "action", actions)


def ticket_alert(item: InboxItem, ui_url: str | None = None) -> Notification:
    """A ticket for a destination with no buttons (Discord, Slack, email): what it is, and
    where to approve it. `ui_url` is the web UI's Signals page, without the login key."""
    notice = ticket_notice(item, buttons=False)
    live = is_live_ref(item.intent.account_ref)
    where = f"Signals in the web UI ({ui_url})" if ui_url else "Signals in the web UI"
    how = (
        ""
        if live  # the body already says how, with the Real money box
        else f"\nApprove, change or reject it in {where}, or with `opentrader inbox`."
    )
    return Notification(notice.title, notice.body + how, "action", link=ui_url)


def drifted(queued: Decimal | None, now: Decimal | None) -> str | None:
    """Why a tap must not place the order at today's price, or None when it may."""
    if queued is None or now is None or queued <= 0:
        return None
    move = abs(now - queued) / queued
    if move <= MAX_DRIFT:
        return None
    return (
        f"the price moved {move:.1%} since the ticket (${queued} to ${now}); "
        "check it in the terminal with `opentrader inbox approve`"
    )


class Approvals:
    def __init__(
        self,
        journal: Journal,
        inbox: Inbox,
        notifier: Notifier,
        *,
        ref: str,
        chat: str,
        place: PlaceTicket,
        buttons: bool = True,
        clock: Callable[[], datetime],
    ) -> None:
        self.journal = scoped(journal)  # this strategy's events only
        self.inbox = inbox
        self.notifier = notifier
        self.ref = ref
        self.chat = chat
        self.place = place
        self.buttons = buttons and isinstance(notifier, ReplyChannel)
        self._clock = clock
        self._failed: dict[str, int] = {}

    def run_once(self) -> list[str]:
        """Act on the taps, send new tickets, and take the buttons off finished ones. A chat
        app error on one ticket is reported and the rest carry on."""
        lines: list[str] = []
        now = self._clock()
        if isinstance(self.notifier, ReplyChannel):
            # drained even with approvals off, so old buttons get an answer instead of a spinner
            for reply in self.notifier.replies():
                try:
                    line = self._tap(reply)
                except Exception as exc:
                    line = f"{self.ref}: couldn't handle a tap, {type(exc).__name__}: {exc}"
                if line:
                    lines.append(line)
        sent = {e.ticket_id or "": e for e in self.journal.events(kind="notice_sent")}
        for item in self.inbox.pending(now):
            if item.ticket_id in sent or self._failed.get(item.ticket_id, 0) >= SEND_TRIES:
                continue
            message = headed(
                ticket_notice(item, self.buttons),
                self.journal.strategy,
                is_live_ref(item.intent.account_ref),
            )
            result = self.notifier.send(message)
            if result.ok:
                self.journal.record(
                    "notice_sent",
                    {"ref": self.ref, "message_id": result.message_id, "buttons": self.buttons},
                    ticket_id=item.ticket_id,
                )
                lines.append(f"{item.ticket_id}: sent to {self.ref}")
            else:
                tries = self._failed[item.ticket_id] = self._failed.get(item.ticket_id, 0) + 1
                gave_up = "; giving up" if tries >= SEND_TRIES else "; will try again"
                lines.append(
                    f"{item.ticket_id}: couldn't send to {self.ref}: {result.error}{gave_up}"
                )
        closed = {e.ticket_id or "" for e in self.journal.events(kind="notice_closed")}
        for ticket_id, notice in sent.items():
            fresh = self.inbox.get(ticket_id, now)
            if ticket_id in closed or fresh is None or fresh.status == "pending":
                continue
            # recorded first, so a message the app can't edit (deleted, say) isn't retried forever
            self.journal.record("notice_closed", {"status": fresh.status}, ticket_id=ticket_id)
            if not notice.payload.get("buttons", True) or not isinstance(
                self.notifier, ReplyChannel
            ):
                continue
            note = f": {fresh.note}" if fresh.note else ""
            try:
                self.notifier.close(
                    str(notice.payload["message_id"]), f"No longer waiting: {fresh.status}{note}."
                )
            except Exception as exc:
                lines.append(f"{ticket_id}: couldn't update the message, {type(exc).__name__}")
        return lines

    def _tap(self, reply: Reply) -> str | None:
        assert isinstance(self.notifier, ReplyChannel)
        if reply.sender_id != self.chat or reply.chat_id != self.chat:
            self.journal.record(
                "notice_refused",
                {
                    "ref": self.ref,
                    "sender": reply.sender_id,
                    "chat": reply.chat_id,
                    "value": reply.value,
                },
            )
            return f"ignored a tap from {reply.sender_id} on {self.ref}: only your own chat counts"
        if not self.buttons:
            self.notifier.answer(reply, "Approvals from the chat are off; use the terminal.")
            return None
        action, _, ticket_id = reply.value.partition(":")
        action = "decline" if action == "reject" else action  # Decline before Reject
        # read now, not at the start of the pass: an earlier tap in this batch may have placed it
        item = self.inbox.get(ticket_id, self._clock())
        if action not in ("approve", "decline") or item is None:
            self.notifier.answer(reply, "That ticket isn't in the inbox.")
            return None
        if item.status != "pending":
            # a second tap: say so in a pop-up, and leave the message showing the first result
            self.notifier.answer(reply, f"Nothing done: the ticket is {item.status}.", True)
            return None
        by = f"{self.ref}:{reply.sender_id}"
        if action == "decline":
            declined = self.inbox.decline(ticket_id, by)
            text = "Rejected." if declined else "Nothing done: it is being placed elsewhere."
        else:
            text = self.place(item, by)
        fresh = self.inbox.get(ticket_id, self._clock())
        if fresh is not None and fresh.status == "pending":
            # still waiting (blocked, say, or the market is shut): keep the buttons for later
            self.notifier.answer(reply, text, keep_buttons=True)
        else:
            self.journal.record(
                "notice_closed", {"status": fresh.status if fresh else "?"}, ticket_id=ticket_id
            )
            self.notifier.answer(reply, text)
        return f"{ticket_id}: {action} on {self.ref}: {text}"


# -- the morning brief -------------------------------------------------------------------


def _money(value: Decimal) -> str:
    return f"${value:,.2f}"


def _signed(value: Decimal) -> str:
    return f"{'+' if value >= 0 else '-'}${abs(value):,.2f}"


def morning_brief(
    *,
    now: datetime,
    journal: Journal,
    inbox: Inbox,
    calendar: MarketCalendar,
    account: Account | None,
    positions: Sequence[Position] = (),
    quotes: dict[str, Quote] | None = None,
    halted: bool = False,
    account_ref: str | None = None,
) -> Notification:
    """The day ahead in one message: the market, the account, what waits for the user, and
    how the last day and month went. Facts from the broker and the journal only, no model."""
    local = now.astimezone(MARKET_TZ)
    day = local.date()
    lines = []
    closure = calendar.closure(day)
    if closure:
        lines.append(f"The market is closed today for {closure}.")
    else:
        close = calendar.close_time(day)
        early = " (early close)" if close.hour < 16 else ""
        lines.append(f"The market is open 9:30 to {close.hour}:{close.minute:02d}{early}.")
    if halted:
        lines.append("The kill switch is on: no new orders until `opentrader resume`.")

    if account is None:
        lines.append("\nNo broker connected, so no account or positions.")
    else:
        lines.append(
            f"\n{account.account_ref}: equity {_money(account.equity)}, cash {_money(account.cash)}"
        )
        quotes = quotes or {}
        if positions:
            lines.append(f"Positions ({len(positions)}):")
        for p in positions:
            qty = f"{p.quantity.normalize():f}"
            line = f"  {describe_contract(p.instrument)} {qty} @ {p.avg_price}"
            quote = quotes.get(p.instrument.symbol)
            # what closing would get: the bid for a long, the ask for a short
            last = (quote.last or (quote.bid if p.quantity > 0 else quote.ask)) if quote else None
            mult = multiplier(p.instrument)
            if last is None and p.market_value is not None and p.quantity:
                last = p.market_value / p.quantity / mult
            if last is not None:
                pnl = (last - p.avg_price) * p.quantity * mult
                cost = abs(p.quantity) * p.avg_price * mult
                pct = pnl / cost if cost else Decimal(0)
                line += f", now {last:.2f}, {_signed(pnl)} ({pct:+.1%})"
            lines.append(line)
        if not positions:
            lines.append("No open positions.")

    waiting = inbox.pending(now)
    if waiting:
        lines.append(f"\nWaiting for you ({len(waiting)}):")
        for item in waiting:
            i = item.intent
            money = " (live, real money)" if is_live_ref(i.account_ref) else ""
            lines.append(
                f"  {item.ticket_id} {i.side.value.upper()} {i.quantity.normalize():f} "
                f"{i.instrument.symbol} from {item.origin}{money}"
            )
        if any(is_live_ref(item.intent.account_ref) for item in waiting):
            lines.append(BRIEF_LIVE_NOTE)
    else:
        lines.append("\nNothing waiting for you in Signals.")

    since = now - timedelta(days=1)
    signals = journal.count("signal", since=since)
    tickets = journal.count("queued", since=since)
    orders = journal.count("approval", since=since)
    fills = journal.count("fill", since=since)
    lines.append(
        f"\nLast 24 hours: {signals} signal{'s' * (signals != 1)}, "
        f"{tickets} ticket{'s' * (tickets != 1)}, {orders} order{'s' * (orders != 1)} placed, "
        f"{fills} fill{'s' * (fills != 1)}."
    )
    month = trade_results(journal, since=now - timedelta(days=30)).summary
    if month.trades:
        rate = f" ({month.win_rate:.0f}% won)" if month.win_rate is not None else ""
        lines.append(
            f"Last 30 days: {month.trades} closed trade{'s' * (month.trades != 1)}, "
            f"{month.wins} won{rate}, P&L {_signed(month.pnl)}."
        )
    else:
        lines.append("Last 30 days: no closed trades.")
    title = f"Morning brief, {local.strftime('%a %d %b')}"
    # the strategy's own account says LIVE even when the broker couldn't be opened
    live = is_live_ref(account_ref or "") or (
        account is not None and is_live_ref(account.account_ref)
    )
    return headed(Notification(title, "\n".join(lines)), scoped(journal).strategy, live)
