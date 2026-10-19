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
from datetime import datetime, timedelta
from decimal import Decimal

from ..core.models import Account, Position, Quote
from ..core.ports import Action, Notification, Notifier, Reply, ReplyChannel
from ..governance.calendar import MARKET_TZ, MarketCalendar
from ..journal import Journal
from ..journal.results import trade_results
from .inbox import Inbox, InboxItem

MAX_DRIFT = Decimal("0.02")  # a tap places the order only within 2% of the ticket's price
SEND_TRIES = 3

# (ticket, who approved) -> what happened, in a sentence the user reads in the chat
PlaceTicket = Callable[[InboxItem, str], str]


def ticket_notice(item: InboxItem, buttons: bool) -> Notification:
    i = item.intent
    qty = f"{i.quantity.normalize():f}"
    how = f"limit {i.limit_price}" if i.limit_price is not None else i.order_type.value
    est = f", about ${item.est_notional:,.2f}" if item.est_notional is not None else ""
    lines = [f"{i.side.value.upper()} {qty} {i.instrument.symbol} {how}{est}"]
    stops = [
        f"{name} {value}"
        for name, value in (("stop-loss", i.stop_loss), ("take-profit", i.take_profit))
        if value is not None
    ]
    if stops:
        lines.append(", ".join(stops))
    lines.append(f"From {item.origin}" + (f", {item.playbook} playbook" if item.playbook else ""))
    if i.rationale:
        lines.append(f"Why: {i.rationale}")
    expires = item.expires_at.astimezone(MARKET_TZ).strftime("%H:%M")
    lines.append(f"Expires at {expires} New York time. Approving checks it again first.")
    actions = (
        (
            Action("Approve", f"approve:{item.ticket_id}"),
            Action("Decline", f"decline:{item.ticket_id}"),
        )
        if buttons
        else ()
    )
    return Notification(f"Ticket {item.ticket_id}", "\n".join(lines), "action", actions)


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
        self.journal = journal
        self.inbox = inbox
        self.notifier = notifier
        self.ref = ref
        self.chat = chat
        self.place = place
        self.buttons = buttons and isinstance(notifier, ReplyChannel)
        self._clock = clock
        self._failed: dict[str, int] = {}

    def run_once(self) -> list[str]:
        """Act on the taps, send new tickets, and take the buttons off finished ones."""
        lines: list[str] = []
        now = self._clock()
        items = {i.ticket_id: i for i in self.inbox.items(now)}
        sent = {
            e.ticket_id or "": e.payload["message_id"]
            for e in self.journal.events(kind="notice_sent")
        }
        closed = {e.ticket_id or "" for e in self.journal.events(kind="notice_closed")}
        if self.buttons:
            assert isinstance(self.notifier, ReplyChannel)
            for reply in self.notifier.replies():
                line = self._tap(reply, items, closed)
                if line:
                    lines.append(line)
        for item in items.values():
            if item.status != "pending" or item.ticket_id in sent:
                continue
            if self._failed.get(item.ticket_id, 0) >= SEND_TRIES:
                continue
            result = self.notifier.send(ticket_notice(item, self.buttons))
            if result.ok:
                self.journal.record(
                    "notice_sent",
                    {"ref": self.ref, "message_id": result.message_id},
                    ticket_id=item.ticket_id,
                )
                lines.append(f"{item.ticket_id}: sent to {self.ref}")
            else:
                tries = self._failed[item.ticket_id] = self._failed.get(item.ticket_id, 0) + 1
                gave_up = "; giving up" if tries >= SEND_TRIES else "; will try again"
                lines.append(
                    f"{item.ticket_id}: couldn't send to {self.ref}: {result.error}{gave_up}"
                )
        if self.buttons:
            assert isinstance(self.notifier, ReplyChannel)
            for ticket_id, message_id in sent.items():
                fresh = self.inbox.get(ticket_id, now)
                if ticket_id in closed or fresh is None or fresh.status == "pending":
                    continue
                note = f": {fresh.note}" if fresh.note else ""
                self.notifier.close(str(message_id), f"No longer waiting: {fresh.status}{note}.")
                self.journal.record("notice_closed", {"status": fresh.status}, ticket_id=ticket_id)
        return lines

    def _tap(self, reply: Reply, items: dict[str, InboxItem], closed: set[str]) -> str | None:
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
        action, _, ticket_id = reply.value.partition(":")
        item = items.get(ticket_id)
        if action not in ("approve", "decline") or item is None:
            self.notifier.answer(reply, "That ticket isn't in the inbox.")
            return None
        by = f"{self.ref}:{reply.sender_id}"
        if item.status != "pending":
            text = f"Nothing done: the ticket is {item.status}."
        elif action == "decline":
            self.inbox.resolve(ticket_id, "declined", by)
            text = "Declined."
        else:
            text = self.place(item, by)
        fresh = self.inbox.get(ticket_id, self._clock())
        if fresh is not None and fresh.status == "pending":
            # still waiting (blocked, say, or the market is shut): keep the buttons for later
            self.notifier.answer(reply, text, keep_buttons=True)
        else:
            self.notifier.answer(reply, text)
            self.journal.record(
                "notice_closed", {"status": fresh.status if fresh else "?"}, ticket_id=ticket_id
            )
            closed.add(ticket_id)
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
            line = f"  {p.instrument.symbol} {qty} @ {p.avg_price}"
            quote = quotes.get(p.instrument.symbol)
            last = (quote.last or quote.bid) if quote else None
            if last is None and p.market_value is not None and p.quantity:
                last = p.market_value / p.quantity
            if last is not None:
                pnl = (last - p.avg_price) * p.quantity
                pct = (last - p.avg_price) / p.avg_price if p.avg_price else Decimal(0)
                line += f", now {last:.2f}, {_signed(pnl)} ({pct:+.1%})"
            lines.append(line)
        if not positions:
            lines.append("No open positions.")

    waiting = inbox.pending(now)
    if waiting:
        lines.append(f"\nWaiting for you ({len(waiting)}):")
        for item in waiting:
            i = item.intent
            lines.append(
                f"  {item.ticket_id} {i.side.value.upper()} {i.quantity.normalize():f} "
                f"{i.instrument.symbol} from {item.origin}"
            )
    else:
        lines.append("\nNothing waiting in the inbox.")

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
    return Notification(title, "\n".join(lines))
