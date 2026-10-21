"""Standing approval rules: orders the user has agreed in advance to approve without a prompt.

A rule such as "paper orders up to $500" approves a ticket on the user's behalf. It never
loosens a risk check: the gate asks a rule only after every check has passed, exactly where it
would otherwise prompt the user. Rules are written to the journal (`rule_added`,
`rule_revoked`), so the list is replayed from history and every change stays on record. Only
the user adds or revokes them, from the command line or the web UI; the model has no tool
for it.

Hard limits no rule can get past: rules cover paper accounts only, and no rule can approve
an order over `HARD_MAX_AUTO_NOTIONAL`.
"""

from __future__ import annotations

import math
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from ..core.models import Side
from ..journal import Journal

HARD_MAX_AUTO_NOTIONAL = Decimal("25000")
Status = Literal["active", "revoked", "expired"]


@dataclass(frozen=True)
class StandingRule:
    rule_id: str
    max_notional: Decimal
    created_at: datetime
    created_by: str = "user:local"
    symbols: frozenset[str] = frozenset()  # empty covers any symbol
    sides: frozenset[Side] = frozenset({Side.BUY, Side.SELL})
    account_ref: str | None = None  # None covers every paper account
    playbook: str | None = None  # None covers sessions with any playbook or none
    max_per_day: int | None = None
    expires_at: datetime | None = None
    note: str = ""

    def describe(self) -> str:
        parts = [f"paper orders up to ${self.max_notional:,.2f}"]
        if self.symbols:
            parts.append("in " + ", ".join(sorted(self.symbols)))
        if len(self.sides) == 1:
            parts.append(f"{next(iter(self.sides)).value}s only")
        if self.account_ref:
            parts.append(f"on {self.account_ref}")
        if self.playbook:
            parts.append(f"from the {self.playbook} playbook")
        if self.max_per_day is not None:
            parts.append(f"at most {self.max_per_day} a day")
        if self.expires_at is not None:
            parts.append(f"until {self.expires_at.astimezone():%Y-%m-%d %H:%M}")
        return ", ".join(parts)

    def to_payload(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "max_notional": str(self.max_notional),
            "created_at": self.created_at.isoformat(),
            "created_by": self.created_by,
            "symbols": sorted(self.symbols),
            "sides": sorted(s.value for s in self.sides),
            "account_ref": self.account_ref,
            "playbook": self.playbook,
            "max_per_day": self.max_per_day,
            "expires_at": self.expires_at.isoformat() if self.expires_at else None,
            "note": self.note,
        }

    @classmethod
    def from_payload(cls, data: dict[str, Any]) -> StandingRule:
        expires = data.get("expires_at")
        return cls(
            rule_id=data["rule_id"],
            max_notional=Decimal(data["max_notional"]),
            created_at=datetime.fromisoformat(data["created_at"]),
            created_by=data.get("created_by", "user:local"),
            symbols=frozenset(data.get("symbols", ())),
            sides=frozenset(Side(s) for s in data.get("sides", ("buy", "sell"))),
            account_ref=data.get("account_ref"),
            playbook=data.get("playbook"),
            max_per_day=data.get("max_per_day"),
            expires_at=datetime.fromisoformat(expires) if expires else None,
            note=data.get("note", ""),
        )


@dataclass(frozen=True)
class RuleRecord:
    rule: StandingRule
    status: Status
    changed_at: datetime | None = None  # when it was revoked or expired
    changed_by: str | None = None


class StandingRules:
    """The user's standing approvals, kept in the journal."""

    def __init__(
        self, journal: Journal, *, clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    ) -> None:
        self.journal = journal
        self._clock = clock

    # -- changes, from the command line --------------------------------------------------
    def add(
        self,
        max_notional: Decimal,
        *,
        symbols: Iterable[str] = (),
        sides: Iterable[Side] = (Side.BUY, Side.SELL),
        account_ref: str | None = None,
        playbook: str | None = None,
        max_per_day: int | None = None,
        expires_at: datetime | None = None,
        note: str = "",
        by: str = "user:local",
    ) -> StandingRule:
        if not max_notional.is_finite() or max_notional <= 0:
            raise ValueError("max_notional must be more than zero")
        if max_notional > HARD_MAX_AUTO_NOTIONAL:
            raise ValueError(
                f"a standing rule can approve at most ${HARD_MAX_AUTO_NOTIONAL:,} per order "
                "(a hard limit)"
            )
        if max_per_day is not None and max_per_day < 1:
            raise ValueError("max_per_day must be at least 1")
        now = self._clock()
        if expires_at is not None and expires_at <= now:
            raise ValueError("the expiry is already in the past")
        side_set = frozenset(sides)
        if not side_set:
            raise ValueError("a rule must cover buys, sells or both")
        rule = StandingRule(
            rule_id=f"r-{uuid.uuid4().hex[:6]}",
            max_notional=max_notional,
            created_at=now,
            created_by=by,
            symbols=frozenset(s.strip().upper() for s in symbols if s.strip()),
            sides=side_set,
            account_ref=account_ref,
            playbook=playbook,
            max_per_day=max_per_day,
            expires_at=expires_at,
            note=note,
        )
        self.journal.record("rule_added", {"rule": rule.to_payload()}, account_ref=account_ref)
        return rule

    def revoke(self, rule_id: str, *, by: str = "user:local") -> StandingRule:
        record = next((r for r in self.records() if r.rule.rule_id == rule_id), None)
        if record is None:
            raise KeyError(f"no standing rule {rule_id!r}")
        if record.status != "active":
            raise KeyError(f"standing rule {rule_id} is already {record.status}")
        self.journal.record(
            "rule_revoked", {"rule_id": rule_id, "by": by}, account_ref=record.rule.account_ref
        )
        return record.rule

    def add_from_text(
        self,
        max_notional: Any,
        *,
        days: Any = None,
        side: str | None = None,
        symbols: Iterable[str] = (),
        account_ref: str | None = None,
        playbook: str | None = None,
        max_per_day: Any = None,
        note: str = "",
        by: str = "user:local",
    ) -> StandingRule:
        """`add` from what the user typed (`opentrader rules add`, the web UI's form): the
        numbers are checked first. Raises ValueError saying what's wrong."""
        try:
            limit = Decimal(str(max_notional).strip())
        except InvalidOperation:
            raise ValueError(f"max notional {max_notional!r} is not a number") from None
        expires = None
        if days is not None and str(days).strip():
            try:
                count = float(days)
                if not math.isfinite(count) or count <= 0:
                    raise ValueError
                expires = self._clock() + timedelta(days=count)
            except (ValueError, OverflowError):
                raise ValueError(f"days must be a positive number of days, not {days}") from None
        per_day = None
        if max_per_day is not None and str(max_per_day).strip():
            try:
                per_day = int(str(max_per_day).strip())
            except ValueError:
                raise ValueError(f"per day must be a whole number, not {max_per_day}") from None
        if side not in (None, "", "both", "buy", "sell"):
            raise ValueError("side must be buy, sell or both")
        sides = [Side(side)] if side in ("buy", "sell") else [Side.BUY, Side.SELL]
        return self.add(
            limit,
            symbols=[s for group in symbols for s in str(group).split(",")],
            sides=sides,
            account_ref=account_ref or None,
            playbook=playbook or None,
            max_per_day=per_day,
            expires_at=expires,
            note=note,
            by=by,
        )

    # -- reading -------------------------------------------------------------------------
    def records(self) -> list[RuleRecord]:
        """Every rule ever added, oldest first, with its current status."""
        rules: dict[str, StandingRule] = {}
        revoked: dict[str, tuple[datetime, str]] = {}
        for event in self.journal.events(kind="rule_added"):
            rule = StandingRule.from_payload(event.payload["rule"])
            rules[rule.rule_id] = rule
        for event in self.journal.events(kind="rule_revoked"):
            revoked.setdefault(event.payload["rule_id"], (event.ts, event.payload.get("by", "")))
        now = self._clock()
        out = []
        for rule in rules.values():
            if rule.rule_id in revoked:
                at, by = revoked[rule.rule_id]
                out.append(RuleRecord(rule, "revoked", at, by))
            elif rule.expires_at is not None and rule.expires_at <= now:
                out.append(RuleRecord(rule, "expired", rule.expires_at))
            else:
                out.append(RuleRecord(rule, "active"))
        return out

    def active(self) -> list[StandingRule]:
        return [r.rule for r in self.records() if r.status == "active"]

    def uses_since(self, rule_id: str, since: datetime) -> int:
        approvals = self.journal.events(kind="approval", since=since)
        who = f"rule:{rule_id}"
        return sum(1 for e in approvals if e.payload["approval"]["approved_by"] == who)

    def match(
        self,
        *,
        mode: str,
        account_ref: str,
        symbol: str,
        side: Side,
        notional: Decimal | None,
        day_start: datetime,
        playbook: str | None = None,
    ) -> StandingRule | None:
        """The first active rule that covers this order, or None to ask the user."""
        if mode != "paper" or notional is None:  # hard limit: paper accounts only
            return None
        for rule in self.active():
            if notional > min(rule.max_notional, HARD_MAX_AUTO_NOTIONAL):
                continue
            if rule.symbols and symbol not in rule.symbols:
                continue
            if side not in rule.sides:
                continue
            if rule.account_ref is not None and rule.account_ref != account_ref:
                continue
            if rule.playbook is not None and rule.playbook != playbook:
                continue
            if rule.max_per_day is not None:
                if self.uses_since(rule.rule_id, day_start) >= rule.max_per_day:
                    continue
            return rule
        return None
