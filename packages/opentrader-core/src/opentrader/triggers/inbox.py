"""The inbox: tickets from unattended runs, waiting for the user.

A signal or a scheduled job runs the agent with nobody at the terminal. Its proposals still
go through every risk check, but instead of asking anyone the gate puts the ticket here. The
user approves or declines it later (`opentrader inbox`), and approving re-runs the risk checks
against fresh prices first. A ticket left alone expires, because the idea behind it goes stale.

The inbox lives in the journal as `inbox_added` and `inbox_resolved` events, so it survives
restarts and its whole history stays on record. Whoever places or declines a ticket first
claims it (`inbox_claimed`), atomically even across processes, so a terminal and a Telegram
tap can't both place the same ticket.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

from ..core.models import OrderIntent
from ..core.serialize import intent_from_json
from ..governance.gate import Ticket
from ..governance.reviewer import Review
from ..journal import Journal, JournalEvent, scoped

DEFAULT_TTL = timedelta(hours=2)
CLAIM_TTL = timedelta(minutes=15)  # a claim left by a process that died stops counting
# changed: the user changed it, and the changed order waits as a new ticket (see `change`)
Status = Literal["pending", "approved", "declined", "expired", "changed"]


@dataclass(frozen=True)
class InboxItem:
    ticket_id: str
    intent: OrderIntent
    origin: str  # signal:<id> or job:<name>
    playbook: str | None
    est_price: Decimal | None
    est_notional: Decimal | None
    created_at: datetime
    expires_at: datetime
    status: Status = "pending"
    note: str = ""
    ref_price: Decimal | None = None  # the market price when it was queued, for drift checks
    review: Review | None = None  # the reviewer's verdict when it was queued
    team: str | None = None  # the team whose lead proposed it
    by: str = ""  # who approved, declined or changed it


class Inbox:
    def __init__(
        self,
        journal: Journal,
        ttl: timedelta = DEFAULT_TTL,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.journal = scoped(journal)  # this strategy's events only
        self.ttl = ttl
        self._clock = clock or journal.clock
        # What `items` has read so far. The journal only grows, so each call reads just the
        # events added since the last one: the web UI asks on every page.
        self._read_lock = threading.Lock()
        self._added: list[InboxItem] = []
        self._resolved: dict[str, tuple[Status, str, str]] = {}
        self._seen_added = 0
        self._seen_resolved = 0

    def add(self, ticket: Ticket, expires_at: datetime | None = None) -> None:
        """Put a ticket in the inbox until `expires_at` (by default, its ttl from now)."""
        payload: dict[str, Any] = {
            "intent": ticket.intent,
            "origin": ticket.intent.source,
            "playbook": ticket.playbook,
            "est_price": ticket.est_price,
            "est_notional": ticket.est_notional,
            "ref_price": ticket.ref_price,
            "expires_at": expires_at or ticket.created_at + self.ttl,
            "review": ticket.review.to_payload() if ticket.review is not None else None,
        }
        if ticket.team:
            payload["team"] = ticket.team
        self.journal.record(
            "inbox_added",
            payload,
            account_ref=ticket.intent.account_ref,
            ticket_id=ticket.ticket_id,
        )

    def claim(self, ticket_id: str, by: str) -> int | None:
        """Take a pending ticket to place or decline it. Returns the claim's id, or None when
        the ticket is no longer pending or someone else holds it."""
        now = self._clock()

        def free(events: list[JournalEvent]) -> bool:
            added = next((e for e in events if e.kind == "inbox_added"), None)
            if added is None or now >= datetime.fromisoformat(added.payload["expires_at"]):
                return False
            last = _last_claim_or_resolve(events)
            if last is None or last.kind == "inbox_released":
                return True
            if _sending(events, last):  # the process may have died with the order out
                return False
            return last.kind == "inbox_claimed" and now - last.ts > CLAIM_TTL

        return self.journal.record_if("inbox_claimed", {"by": by}, ticket_id=ticket_id, allow=free)

    def holds(self, ticket_id: str, claim: int) -> bool:
        """Whether `claim` is still the ticket's claim and the ticket hasn't expired, checked
        again just before an order goes out: the y/n prompt may have sat open a long time."""
        events = self.journal.events(ticket_id=ticket_id)
        added = next((e for e in events if e.kind == "inbox_added"), None)
        if added is None or self._clock() >= datetime.fromisoformat(added.payload["expires_at"]):
            return False
        last = _last_claim_or_resolve(events)
        return last is not None and last.id == claim

    def sending(self, ticket_id: str) -> None:
        """Mark a claimed ticket as going out to the broker now. From here on its claim never
        lapses (unless released): a process that dies mid-send may have placed the order, so
        the ticket can't be placed again, only expire."""
        self.journal.record("inbox_sending", {}, ticket_id=ticket_id)

    def release(self, ticket_id: str) -> None:
        """Give a claimed ticket back: it wasn't placed (blocked, say) and is still pending."""
        self.journal.record("inbox_released", {}, ticket_id=ticket_id)

    def decline(self, ticket_id: str, by: str, note: str = "") -> bool:
        if self.claim(ticket_id, by) is None:
            return False
        self.resolve(ticket_id, "declined", by, note)
        return True

    def resolve(self, ticket_id: str, status: Status, by: str, note: str = "") -> None:
        self.journal.record(
            "inbox_resolved",
            {"status": status, "by": by, "note": note},
            ticket_id=ticket_id,
        )

    def items(self, now: datetime) -> list[InboxItem]:
        """Every ticket that came through the inbox, oldest first, with its current status."""
        with self._read_lock:
            for e in self.journal.events(kind="inbox_resolved", after=self._seen_resolved):
                p = e.payload
                self._resolved[e.ticket_id or ""] = (p["status"], p["note"], p.get("by", ""))
                self._seen_resolved = e.id
            for e in self.journal.events(kind="inbox_added", after=self._seen_added):
                p = e.payload
                self._added.append(
                    InboxItem(
                        e.ticket_id or "",
                        intent_from_json(p["intent"]),
                        p.get("origin", ""),
                        p.get("playbook"),
                        _dec(p.get("est_price")),
                        _dec(p.get("est_notional")),
                        e.ts,
                        datetime.fromisoformat(p["expires_at"]),
                        ref_price=_dec(p.get("ref_price")),
                        review=Review.from_payload(p["review"]) if p.get("review") else None,
                        team=p.get("team") or p.get("desk"),  # "desk" before teams were renamed
                    )
                )
                self._seen_added = e.id
            added, resolved = list(self._added), dict(self._resolved)
        out = []
        for item in added:
            if item.ticket_id in resolved:
                status, note, by = resolved[item.ticket_id]
                out.append(replace(item, status=status, note=note, by=by))
            elif now >= item.expires_at:
                out.append(replace(item, status="expired"))
            else:
                out.append(item)
        return out

    def pending(self, now: datetime) -> list[InboxItem]:
        return [i for i in self.items(now) if i.status == "pending"]

    def get(self, ticket_id: str, now: datetime) -> InboxItem | None:
        return next((i for i in self.items(now) if i.ticket_id == ticket_id), None)


def _last_claim_or_resolve(events: list[JournalEvent]) -> JournalEvent | None:
    kinds = ("inbox_claimed", "inbox_released", "inbox_resolved")
    return next((e for e in reversed(events) if e.kind in kinds), None)


def _sending(events: list[JournalEvent], claim: JournalEvent) -> bool:
    return any(e.kind == "inbox_sending" and e.id > claim.id for e in events)


def _dec(value: str | None) -> Decimal | None:
    return None if value is None else Decimal(value)
