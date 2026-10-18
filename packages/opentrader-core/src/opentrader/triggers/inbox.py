"""The inbox: tickets from unattended runs, waiting for the user.

A signal or a scheduled job runs the agent with nobody at the terminal. Its proposals still
go through every risk check, but instead of asking anyone the gate puts the ticket here. The
user approves or declines it later (`opentrader inbox`), and approving re-runs the risk checks
against fresh prices first. A ticket left alone expires, because the idea behind it goes stale.

The inbox lives in the journal as `inbox_added` and `inbox_resolved` events, so it survives
restarts and its whole history stays on record.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Literal

from ..core.models import OrderIntent
from ..core.serialize import intent_from_json
from ..governance.gate import Ticket
from ..journal import Journal

DEFAULT_TTL = timedelta(hours=2)
Status = Literal["pending", "approved", "declined", "expired"]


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


class Inbox:
    def __init__(self, journal: Journal, ttl: timedelta = DEFAULT_TTL) -> None:
        self.journal = journal
        self.ttl = ttl

    def add(self, ticket: Ticket) -> None:
        self.journal.record(
            "inbox_added",
            {
                "intent": ticket.intent,
                "origin": ticket.intent.source,
                "playbook": ticket.playbook,
                "est_price": ticket.est_price,
                "est_notional": ticket.est_notional,
                "expires_at": ticket.created_at + self.ttl,
            },
            account_ref=ticket.intent.account_ref,
            ticket_id=ticket.ticket_id,
        )

    def resolve(self, ticket_id: str, status: Status, by: str, note: str = "") -> None:
        self.journal.record(
            "inbox_resolved",
            {"status": status, "by": by, "note": note},
            ticket_id=ticket_id,
        )

    def items(self, now: datetime) -> list[InboxItem]:
        """Every ticket that came through the inbox, oldest first, with its current status."""
        resolved = {e.ticket_id: e.payload for e in self.journal.events(kind="inbox_resolved")}
        out = []
        for e in self.journal.events(kind="inbox_added"):
            p = e.payload
            expires = datetime.fromisoformat(p["expires_at"])
            status: Status = "pending"
            note = ""
            if e.ticket_id in resolved:
                status, note = resolved[e.ticket_id]["status"], resolved[e.ticket_id]["note"]
            elif now >= expires:
                status = "expired"
            out.append(
                InboxItem(
                    e.ticket_id or "",
                    intent_from_json(p["intent"]),
                    p.get("origin", ""),
                    p.get("playbook"),
                    _dec(p.get("est_price")),
                    _dec(p.get("est_notional")),
                    e.ts,
                    expires,
                    status,
                    note,
                )
            )
        return out

    def pending(self, now: datetime) -> list[InboxItem]:
        return [i for i in self.items(now) if i.status == "pending"]

    def get(self, ticket_id: str, now: datetime) -> InboxItem | None:
        return next((i for i in self.items(now) if i.ticket_id == ticket_id), None)


def _dec(value: str | None) -> Decimal | None:
    return None if value is None else Decimal(value)
