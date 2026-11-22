"""Every idea a strategy got, and what became of it: one list for Signals.

An idea is a signal (from a chat, TradingView, the web UI or `opentrader signal`) or a ticket
a scheduled job put in the inbox. Each has exactly one fate, said in one sentence:

- waiting: a ticket waits for the user to approve, change or reject it;
- working: the signal loop hasn't handed it to the agent yet, or the agent is on it;
- ordered: the user approved a ticket and the order went to the broker;
- skipped: no ticket came of it (the agent passed, the guardrails refused, or it failed);
- rejected: the user rejected its ticket;
- expired: nobody decided before its ticket expired.

Read from the journal only (the signal, inbox and order events), so a slow broker can't
hold up the page, and nothing here writes.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from ..core.models import Instrument
from ..core.serialize import instrument_from_json
from ..core.spreads import describe_intent, limit_words
from ..journal import Journal, scoped
from .inbox import Inbox, InboxItem
from .signals import SignalQueue

Fate = Literal["waiting", "working", "ordered", "skipped", "rejected", "expired"]
FATES: tuple[Fate, ...] = ("waiting", "working", "ordered", "skipped", "rejected", "expired")
WORDS: dict[Fate, str] = {
    "waiting": "Waiting for you",
    "working": "With the agent",
    "ordered": "Ordered",
    "skipped": "Skipped",
    "rejected": "Rejected",
    "expired": "Expired",
}
# the fates a signal can end with; waiting and working are on the way there
ENDS: frozenset[Fate] = frozenset({"ordered", "skipped", "rejected", "expired"})


@dataclass(frozen=True)
class Idea:
    key: str  # the signal's id, or a job ticket's
    at: datetime
    source: str  # where it came from, as the user reads it: "telegram:main", "job friday-review"
    call: str  # what it said: "buy AAPL entry 281 stop 272", or the ticket's order
    fate: Fate
    reason: str  # the fate in one sentence
    tickets: tuple[InboxItem, ...] = ()  # newest last; the pending ones get a card
    signal_id: str | None = None
    author: str = ""
    text: str = ""  # the message it came from, if any
    retry: bool = False  # it failed with no ticket, so it can be handed to the agent again
    instrument: Instrument | None = None

    @property
    def words(self) -> str:
        return WORDS[self.fate]

    @property
    def waiting(self) -> tuple[InboxItem, ...]:
        return tuple(t for t in self.tickets if t.status == "pending")


def ideas(journal: Journal, now: datetime, limit: int = 200) -> list[Idea]:
    """This strategy's ideas, newest first: each signal, and each job ticket."""
    journal = scoped(journal)
    queue = SignalQueue(journal)
    handled = queue.handled()
    retryable = queue.retryable()
    by_origin: dict[str, list[InboxItem]] = {}  # tickets not yet matched to a signal
    for item in Inbox(journal).items(now):
        by_origin.setdefault(item.origin, []).append(item)
    placed = _placed(journal)
    blocked = _blocked(journal)
    out: list[Idea] = []
    for e in journal.events(kind="signal", newest_first=True, limit=limit):
        s = e.payload["signal"]
        sid = s["signal_id"]
        tickets = tuple(by_origin.pop(f"signal:{sid}", []))
        fate, reason = _signal_fate(handled.get(sid), tickets, placed, blocked.get(f"signal:{sid}"))
        out.append(
            Idea(
                sid,
                e.ts,
                str(s.get("source") or ""),
                _call(s),
                fate,
                reason,
                tickets,
                sid,
                str(s.get("author") or ""),
                str(s.get("raw_text") or ""),
                retry=sid in retryable,
                instrument=instrument_from_json(s["instrument"]),
            )
        )
    for origin, rest in by_origin.items():  # a job's tickets, or any other unattended run
        for item in rest:
            fate, reason = _ticket_fate(item, placed)
            if item.status == "changed":
                continue  # its changed order is its own ticket, in the same list
            out.append(
                Idea(
                    item.ticket_id,
                    item.created_at,
                    _origin_words(origin),
                    order_words(item),
                    fate,
                    reason,
                    (item,),
                    instrument=item.intent.instrument,
                )
            )
    out.sort(key=lambda i: i.at, reverse=True)
    return out[:limit]


def order_words(item: InboxItem) -> str:
    """A ticket's order in a few words: "buy 10 MSFT limit 451.80, stop 441"."""
    i = item.intent
    how = limit_words(i) if i.limit_price is not None else i.order_type.value
    words = f"{i.side.value} {i.quantity.normalize():f} {describe_intent(i)} {how}"
    if i.stop_loss is not None:
        words += f", stop {i.stop_loss}"
    if i.take_profit is not None:
        words += f", target {i.take_profit}"
    return words


def _call(s: dict[str, Any]) -> str:
    """What a signal said: its side, symbol and plan."""
    symbol = instrument_from_json(s["instrument"]).symbol
    parts = [f"{s.get('side') or 'idea'} {symbol}"]
    for key in ("entry", "stop"):
        if s.get(key) is not None:
            parts.append(f"{key} {s[key]}")
    if s.get("targets"):
        parts.append("targets " + ", ".join(map(str, s["targets"])))
    return " ".join(parts)


def _origin_words(origin: str) -> str:
    kind, _, name = origin.partition(":")
    if kind == "job":
        return f"job {name}"
    return origin or "unknown"


def _where(by: str) -> str:
    """Where the user decided, when not here: " on telegram:main", else ""."""
    if not by or by.split(":", 1)[0] in ("web", "user"):
        return ""
    ref = by.rsplit(":", 1)[0] if by.count(":") >= 2 else by
    return f" on {ref}"


def _ticket_fate(item: InboxItem, placed: dict[str, str]) -> tuple[Fate, str]:
    if item.status == "pending":
        return "waiting", "Waiting for you to approve, change or reject it."
    if item.status == "approved":
        return "ordered", f"You approved it{_where(item.by)}{placed.get(item.ticket_id, '')}."
    if item.status == "declined":
        note = f": {item.note}" if item.note else ""
        return "rejected", f"You rejected it{_where(item.by)}{note}."
    if item.status == "changed":
        return "rejected", f"You changed it{_where(item.by)}; the change is its own ticket."
    left = item.expires_at - item.created_at
    hours = left.total_seconds() / 3600
    span = f"{hours:g} hour{'s' * (hours != 1)}" if hours >= 1 else f"{left.seconds // 60} minutes"
    return "expired", f"Expired: nobody approved it within {span}."


def _signal_fate(
    done: dict[str, Any] | None,
    tickets: Sequence[InboxItem],
    placed: dict[str, str],
    blocked: str | None,
) -> tuple[Fate, str]:
    live = [t for t in tickets if t.status != "changed"]
    if live:
        fates = [_ticket_fate(t, placed) for t in live]
        for want in ("waiting", "ordered", "rejected", "expired"):
            found = next((f for f in fates if f[0] == want), None)
            if found is not None:
                if want == "waiting" and len(live) > 1:
                    n = sum(1 for f in fates if f[0] == "waiting")
                    return "waiting", f"{n} of its {len(live)} tickets wait for you."
                return found
    if done is None:
        return "working", "The signal loop hands it to the agent next."
    outcome = str(done.get("outcome") or "")
    if done.get("filtered"):
        return "skipped", f"Left out by your filter: {_sentence(str(done['filtered']))}"
    if done.get("skipped"):
        return "skipped", "Skipped: the monthly model usage cap was reached. Retry it later."
    if done.get("failed"):
        return "skipped", f"The agent couldn't finish it: {_sentence(outcome)}"
    if blocked:
        return "skipped", f"Blocked by your guardrails: {_sentence(blocked)}"
    reason = str(done.get("reason") or "")
    if reason:
        return "skipped", f"The agent passed: {_sentence(reason)}"
    if outcome and outcome != "handled":
        return "skipped", _sentence(outcome[:1].upper() + outcome[1:])
    return "skipped", "The agent looked at it and didn't trade."


def _sentence(text: str) -> str:
    text = " ".join(text.split())
    return text if text.endswith((".", "!", "?", "…")) else text + "."


def _placed(journal: Journal) -> dict[str, str]:
    """For each inbox ticket that went out: how its order is doing, as the end of a
    sentence (", filled at 281.08")."""
    gate_ticket = {
        str(e.payload["inbox"]): e.ticket_id or ""
        for e in journal.events(kind="approval")
        if e.payload.get("inbox")
    }
    fills: dict[str, list[dict[str, Any]]] = {}
    for e in journal.events(kind="fill"):
        fills.setdefault(e.ticket_id or "", []).append(e.payload)
    status: dict[str, str] = {}
    for e in journal.events(kind="order"):
        status[e.ticket_id or ""] = str(e.payload["order"].get("status", ""))
    out = {}
    for inbox_id, ticket in gate_ticket.items():
        got = fills.get(ticket)
        if got:
            last = got[-1]
            out[inbox_id] = f", filled at {last.get('price')}"
        elif status.get(ticket):
            out[inbox_id] = f", order {status[ticket].replace('_', ' ')}"
    return out


def _blocked(journal: Journal) -> dict[str, str]:
    """The last check that refused each run's proposal, by origin (signal:<id>)."""
    origin = {
        e.ticket_id or "": str(e.payload["intent"].get("source") or "")
        for e in journal.events(kind="proposal")
    }
    out = {}
    for e in journal.events(kind="risk_check"):
        if e.payload.get("passed", True):
            continue
        failed = [c for c in e.payload.get("checks") or [] if not c.get("passed", True)]
        where = origin.get(e.ticket_id or "")
        if where and failed:
            out[where] = str(failed[0].get("detail") or failed[0].get("name") or "")
    return out
