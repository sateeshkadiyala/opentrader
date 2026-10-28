"""`ApprovedOrder`: the only thing a broker will submit.

Only the governance layer holds the issuer key, so tools and plugins cannot build an approved
order on their own. Python cannot make this airtight against deliberate misuse; it exists so
that bypassing the gate is a visible act in code review, never an accident.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime

from .models import OrderIntent

_ISSUER_KEY = object()


class ApprovalError(PermissionError):
    pass


@dataclass(frozen=True)
class Approval:
    approved_by: str  # "user:<id>" | "rule:<id>"
    approved_at: datetime
    checks_passed: tuple[str, ...]
    note: str = ""


class ApprovedOrder:
    __slots__ = ("intent", "approval", "client_id")

    intent: OrderIntent
    approval: Approval
    # Sent as the broker's client order id where it takes one, and journaled with the
    # approval first, so an order whose answer never came back can be looked up (see
    # `OrderGate.sync`).
    client_id: str

    def __init__(
        self, intent: OrderIntent, approval: Approval, client_id: str, *, _issuer: object
    ) -> None:
        if _issuer is not _ISSUER_KEY:
            raise ApprovalError("ApprovedOrder can only be issued by the governance layer")
        object.__setattr__(self, "intent", intent)
        object.__setattr__(self, "approval", approval)
        object.__setattr__(self, "client_id", client_id)

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError("ApprovedOrder is immutable")

    def __repr__(self) -> str:
        return (
            f"ApprovedOrder(intent={self.intent!r}, approval={self.approval!r}, "
            f"client_id={self.client_id!r})"
        )


def new_client_id() -> str:
    """An order's own id for the broker: `ot-` and 20 hex digits (Alpaca takes up to 48)."""
    return f"ot-{uuid.uuid4().hex[:20]}"


def issue(intent: OrderIntent, approval: Approval, client_id: str | None = None) -> ApprovedOrder:
    """Issue an approved order. Call only from `opentrader.governance`."""
    return ApprovedOrder(intent, approval, client_id or new_client_id(), _issuer=_ISSUER_KEY)
