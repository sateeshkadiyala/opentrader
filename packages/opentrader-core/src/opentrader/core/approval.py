"""`ApprovedOrder`: the only thing a broker will submit.

Only the governance layer holds the issuer key, so tools and plugins cannot build an approved
order on their own. Python cannot make this airtight against deliberate misuse; it exists so
that bypassing the gate is a visible act in code review, never an accident.
"""

from __future__ import annotations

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
    __slots__ = ("intent", "approval")

    intent: OrderIntent
    approval: Approval

    def __init__(self, intent: OrderIntent, approval: Approval, *, _issuer: object) -> None:
        if _issuer is not _ISSUER_KEY:
            raise ApprovalError("ApprovedOrder can only be issued by the governance layer")
        object.__setattr__(self, "intent", intent)
        object.__setattr__(self, "approval", approval)

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError("ApprovedOrder is immutable")

    def __repr__(self) -> str:
        return f"ApprovedOrder(intent={self.intent!r}, approval={self.approval!r})"


def issue(intent: OrderIntent, approval: Approval) -> ApprovedOrder:
    """Issue an approved order. Call only from `opentrader.governance`."""
    return ApprovedOrder(intent, approval, _issuer=_ISSUER_KEY)
