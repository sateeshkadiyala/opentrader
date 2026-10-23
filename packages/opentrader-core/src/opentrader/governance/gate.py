"""The order gate: the only path from a proposal to a broker.

propose ──> risk checks ──> reviewer ──> ticket ──> standing rule or the user ──> ApprovedOrder
                                                 └──> inbox (unattended runs), for the user later

This module is the only caller of `approval.issue`. A standing rule is asked only after every
risk check has passed, in place of the prompt, so it can never wave through a blocked order.
The reviewer (risk.toml's [reviewer], see `reviewer.py`), when on, reads the ticket once the
checks pass. It can only make things stricter: its reject or silence keeps a standing rule
from approving, and in block mode its reject blocks the order like a failed check.
Each step lands in the journal under one ticket id. Orders that rest at the broker are picked
up by `sync`, which journals their fills.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from ..core.approval import Approval, issue
from ..core.models import AssetClass, Order, OrderIntent, OrderStatus
from ..core.options import EXPIRY_EVENTS, SETTLEMENT_SOURCES
from ..core.ports import BrokerPort, MarketDataPort
from ..core.spreads import spread_fills
from ..journal import Journal
from .calendar import MARKET_TZ
from .live import LiveAccounts
from .reviewer import (
    REVIEW_TTL,
    Review,
    Reviewer,
    ReviewInput,
    fingerprint,
    recent_events,
    signal_for,
)
from .risk import (
    RiskContext,
    RiskEngine,
    RiskLimits,
    RiskReport,
    RiskRule,
    max_buy_shares,
)
from .standing import StandingRule, StandingRules

TERMINAL = {OrderStatus.FILLED, OrderStatus.CANCELED, OrderStatus.REJECTED, OrderStatus.EXPIRED}


def sync_note(order: Order) -> str | None:
    """An order `sync` journaled, in words: what happened to an option at expiry ("AAPL 190
    call exercised: bought 100 AAPL at 190"), else its new status. None for the share order
    booked with an exercise or assignment, which the contract's note already tells."""
    event = order.broker_payload.get("option_event")
    if isinstance(event, dict) and event.get("message"):
        return str(event["message"])
    if order.intent.source in SETTLEMENT_SOURCES:
        return None
    return f"order {order.order_id} is now {order.status.value}"


@dataclass(frozen=True)
class Ticket:
    """What the user sees and approves: the order, its estimated cost and the checks it passed."""

    ticket_id: str
    intent: OrderIntent
    mode: str
    est_price: Decimal | None
    est_notional: Decimal | None
    report: RiskReport
    created_at: datetime
    playbook: str | None = None
    ref_price: Decimal | None = None  # the market price the checks saw, even for a limit order
    review: Review | None = None  # the reviewer's verdict, when the reviewer is on
    desk: str | None = None  # the desk whose lead proposed it


TicketApprover = Callable[[Ticket], bool]
Outcome = Literal["blocked", "declined", "no_approver", "queued", "submitted"]


@dataclass(frozen=True)
class ProposalResult:
    ticket_id: str
    outcome: Outcome
    report: RiskReport
    order: Order | None = None
    message: str = ""
    approved_by: str | None = None
    review: Review | None = None


class OrderGate:
    def __init__(
        self,
        broker: BrokerPort,
        market_data: MarketDataPort,
        journal: Journal,
        limits: RiskLimits | None = None,
        approver: TicketApprover | None = None,
        *,
        extra_rules: Sequence[RiskRule] = (),
        standing: StandingRules | None = None,
        on_auto_approve: Callable[[Ticket, StandingRule], None] | None = None,
        halt_path: Path | None = None,
        playbook: str | None = None,
        queue: Callable[[Ticket], None] | None = None,
        approved_by: str = "user:local",
        reviewer: Reviewer | None = None,
        desk: str | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.broker = broker
        self.data = market_data
        self.journal = journal
        self.risk = RiskEngine(limits or RiskLimits(), extra_rules)
        self._extra_rules = tuple(extra_rules)
        self.approver = approver
        self.standing = standing
        self.on_auto_approve = on_auto_approve
        self.halt_path = halt_path
        self.playbook = playbook
        self.queue = queue  # unattended runs: tickets wait in the inbox for the user
        self.approved_by = approved_by
        self.reviewer = reviewer  # asked about each ticket when risk.toml turns it on
        self.desk = desk  # the desk whose lead proposes here; on each proposal, for results
        self._clock = clock

    def set_limits(self, limits: RiskLimits) -> None:
        """Check proposals from now on against `limits` (risk.toml was changed)."""
        self.risk = RiskEngine(limits, self._extra_rules)

    # -- proposals -------------------------------------------------------------------
    def propose(
        self,
        intent: OrderIntent,
        *,
        replacing: Sequence[str] = (),
        reviewed: Review | None = None,
    ) -> ProposalResult:
        """Check `intent`, get it approved and send it. `replacing`: open orders it takes the
        place of (a changed stop, a closed position's exits). The checks see them as gone, so
        the approver cancels them before it says yes; the order is sent only if none of them
        is still open by then. `reviewed`: the reviewer's verdict the user already saw on
        this order (the web UI's review, an inbox ticket), used again instead of asking the
        reviewer twice while it is fresh."""
        self.sync()
        ticket_id = f"t-{uuid.uuid4().hex[:10]}"
        account = intent.account_ref
        proposal: dict[str, Any] = {"intent": intent, "playbook": self.playbook}
        if self.desk:
            proposal["desk"] = self.desk
        self.journal.record(
            "proposal",
            proposal,
            account_ref=account,
            ticket_id=ticket_id,
        )

        ctx = self._context(intent, replacing)
        report = self._engine(ctx).check(ctx)
        self.journal.record(
            "risk_check",
            {"passed": report.passed, "checks": report.checks},
            account_ref=account,
            ticket_id=ticket_id,
        )
        if not report.passed:
            reasons = "; ".join(f"{c.name}: {c.detail}" for c in report.failures)
            return ProposalResult(
                ticket_id, "blocked", report, message=f"blocked by risk checks: {reasons}"
            )

        ticket = Ticket(
            ticket_id,
            intent,
            ctx.mode,
            ctx.order_price,
            ctx.notional,
            report,
            self._clock(),
            self.playbook,
            ctx.reference_price,
            desk=self.desk,
        )
        review = self._review(ticket, ctx, replacing, reviewed)
        if review is not None:
            ticket = replace(ticket, review=review)
            payload = review.to_payload()
            payload["reused"] = reviewed is not None and review.at == reviewed.at
            self.journal.record(
                "ticket_reviewed", payload, account_ref=account, ticket_id=ticket_id
            )
            if review.blocks:
                return ProposalResult(
                    ticket_id,
                    "blocked",
                    report,
                    message="blocked by the reviewer: " + "; ".join(review.reasons),
                    review=review,
                )
        if self.queue is not None:
            # An unattended run (a signal or a scheduled job) never approves its own orders,
            # not even through a standing rule: the ticket waits for the user.
            self.queue(ticket)
            self.journal.record(
                "queued", {"origin": intent.source}, account_ref=account, ticket_id=ticket_id
            )
            return ProposalResult(
                ticket_id,
                "queued",
                report,
                message="waiting in the inbox for the user's approval",
                review=review,
            )
        rule = None
        # Signals are untrusted, so a standing rule never approves an order that came from one.
        # (Standing rules cover paper accounts only, so a live ticket always asks.)
        # Standing rules are written for shares; an option or crypto ticket always asks.
        # A reviewer's reject, or no verdict from it, means a human decides.
        if (
            self.standing is not None
            and not intent.source.startswith("signal:")
            and intent.instrument.asset_class is AssetClass.EQUITY
            and (review is None or not review.needs_human)
        ):
            rule = self.standing.match(
                mode=ctx.mode,
                account_ref=account,
                symbol=intent.instrument.symbol,
                side=intent.side,
                notional=ctx.notional,
                day_start=self._market_day_start(ctx.now),
                playbook=self.playbook,
            )
        if rule is not None:
            approved_by, note = f"rule:{rule.rule_id}", rule.describe()
            if self.on_auto_approve is not None:
                self.on_auto_approve(ticket, rule)
        elif self.approver is None:
            self.journal.record(
                "decline",
                {"by": "system", "reason": "no approver"},
                account_ref=account,
                ticket_id=ticket_id,
            )
            return ProposalResult(
                ticket_id,
                "no_approver",
                report,
                message="nobody can approve tickets here",
                review=review,
            )
        elif not self.approver(ticket):
            self.journal.record(
                "decline", {"by": self.approved_by}, account_ref=account, ticket_id=ticket_id
            )
            return ProposalResult(
                ticket_id, "declined", report, message="the user declined the ticket", review=review
            )
        else:
            approved_by, note = self.approved_by, ""
        still = self._still_open(replacing)
        if still:
            self.journal.record(
                "decline",
                {"by": "system", "reason": f"orders it replaces are still open: {still}"},
                account_ref=account,
                ticket_id=ticket_id,
            )
            return ProposalResult(
                ticket_id,
                "declined",
                report,
                message=f"the orders it replaces are still open ({', '.join(still)})",
                review=review,
            )

        approval = Approval(approved_by, self._clock(), report.passed_names, note)
        self.journal.record(
            "approval", {"approval": approval}, account_ref=account, ticket_id=ticket_id
        )
        try:
            order = self.broker.submit(issue(intent, approval))
        except Exception as exc:
            msg = f"{type(exc).__name__}: {exc}"
            self.journal.record(
                "order_error", {"error": msg}, account_ref=account, ticket_id=ticket_id
            )
            raise
        self._record_order(order, ticket_id)
        message = f"order {order.status.value}"
        if rule is not None:
            message += f" (auto-approved by standing rule {rule.rule_id})"
        return ProposalResult(ticket_id, "submitted", report, order, message, approved_by, review)

    def cancel(self, order_id: str) -> Order:
        order = self.broker.cancel(order_id)
        self._record_order(order, self._ticket_for(order_id))
        return order

    def sync(self) -> list[Order]:
        """Journal status changes of orders that were still open, such as resting limit fills,
        and the stop-loss and take-profit legs a broker places once a bracketed buy fills.
        Orders the broker books for a contract at expiry (linked to the last order on it) are
        journaled the same way, with an `option_exercise`, `option_assignment` or
        `option_expired` event saying what happened.

        Also takes the day's opening equity snapshot, the daily-loss baseline, the first time it
        runs each market day. The CLI calls this when a session starts and after every turn.
        """
        account = self.broker.account()
        self._start_of_day_equity(
            account.account_ref, account.equity, self._market_day_start(self._clock())
        )
        known = self._journaled_orders()
        if not known:
            return []
        changed = []
        for order in self.broker.orders():
            if order.order_id in known:
                status, ticket_id = known[order.order_id]
                if OrderStatus(status) in TERMINAL:
                    continue
            elif order.parent_id in known:  # a bracket leg, placed once its buy filled
                ticket_id = known[order.parent_id][1]
            else:
                continue
            if self._record_order(order, ticket_id):
                changed.append(order)
        return changed

    def check(self, intent: OrderIntent, *, replacing: Sequence[str] = ()) -> Ticket:
        """The ticket `propose` would show for `intent` right now, with every risk check and
        the reviewer's verdict (when the checks pass and the reviewer is on), but nothing
        journaled, approved or sent: for a screen that shows the user the ticket before they
        approve it. `propose` runs every check again when they do; pass it the ticket's
        review to use that verdict again."""
        ctx = self._context(intent, replacing)
        report = self._engine(ctx).check(ctx)
        ticket = Ticket(
            "preview",
            intent,
            ctx.mode,
            ctx.order_price,
            ctx.notional,
            report,
            self._clock(),
            self.playbook,
            ctx.reference_price,
            desk=self.desk,
        )
        if not report.passed:
            return ticket
        return replace(ticket, review=self._review(ticket, ctx, replacing, None))

    # -- helpers ---------------------------------------------------------------------
    def _review(
        self,
        ticket: Ticket,
        ctx: RiskContext,
        replacing: Sequence[str],
        reviewed: Review | None,
    ) -> Review | None:
        """The reviewer's verdict on a ticket that passed every check; None when it is off.
        A verdict the user saw is used again if it is about this very order, from the same
        model, and under REVIEW_TTL old; the mode is always today's risk.toml."""
        if self.reviewer is None:
            return None
        limits = self._engine(ctx).limits
        model = self.reviewer.model_for(limits.reviewer_model)
        if model is None:
            return None
        mode = limits.reviewer_mode
        order = fingerprint(ticket.intent, replacing)
        if (
            reviewed is not None
            and reviewed.order == order
            and reviewed.model == model
            and timedelta(0) <= self._clock() - reviewed.at <= REVIEW_TTL
        ):
            return reviewed if reviewed.mode == mode else replace(reviewed, mode=mode)
        intent = ticket.intent
        data = ReviewInput(
            intent=intent,
            mode=ticket.mode,
            report=ticket.report,
            quote=ctx.quote,
            account=ctx.account,
            positions=ctx.positions,
            est_price=ticket.est_price,
            est_notional=ticket.est_notional,
            playbook=self.playbook,
            playbook_text=self.reviewer.playbook_text,
            signal=signal_for(self.journal, intent.source),
            recent=recent_events(self.journal, intent.instrument.symbol),
        )
        return self.reviewer.review(model, mode, data, order, limits.reviewer_timeout_seconds)

    def size_buy(self, intent: OrderIntent) -> dict:
        """The largest buy of `intent`'s symbol the sizing checks would pass right now."""
        ctx = self._context(intent)
        return max_buy_shares(ctx, self._engine(ctx).limits)

    def limits_for(self, account_ref: str) -> RiskLimits:
        """The limits an order on this account is checked against."""
        if self.broker.mode != "paper":
            live = LiveAccounts(self.journal).get(account_ref)
            if live is not None:
                return live.limits(self.risk.limits)
        return self.risk.limits

    def _engine(self, ctx: RiskContext) -> RiskEngine:
        """The risk engine for this order: a live account's caps tighten risk.toml."""
        if ctx.live is None:
            return self.risk
        return RiskEngine(ctx.live.limits(self.risk.limits), self._extra_rules)

    def _still_open(self, order_ids: Sequence[str]) -> list[str]:
        if not order_ids:
            return []
        open_now = {o.order_id for o in self.broker.orders() if o.status not in TERMINAL}
        return [i for i in order_ids if i in open_now]

    def _context(self, intent: OrderIntent, replacing: Sequence[str] = ()) -> RiskContext:
        now = self._clock()
        try:
            quote = self.data.quote(intent.instrument)
        except Exception:
            quote = None  # the price check reports it
        leg_quotes = []
        for leg in intent.legs:  # a spread: every leg's quote (the first is `quote`)
            if leg.instrument == intent.instrument:
                leg_quotes.append(quote)
                continue
            try:
                leg_quotes.append(self.data.quote(leg.instrument))
            except Exception:
                leg_quotes.append(None)
        account = self.broker.account()
        day_start = self._market_day_start(now)
        mode = self.broker.mode
        live = LiveAccounts(self.journal).get(intent.account_ref) if mode != "paper" else None
        return RiskContext(
            intent=intent,
            mode=mode,
            account=account,
            positions=self.broker.positions(),
            open_orders=[
                o
                for o in self.broker.orders()
                if o.status not in TERMINAL and o.order_id not in replacing
            ],
            quote=quote,
            orders_today=self.journal.count(
                "approval", account_ref=intent.account_ref, since=day_start
            ),
            # the broker's equity at the last close where it gives one: the first equity this
            # process saw today may already be down on the day
            start_of_day_equity=account.last_close_equity
            or self._start_of_day_equity(account.account_ref, account.equity, day_start),
            now=now,
            halted=bool(self.halt_path and self.halt_path.exists()),
            live=live,
            leg_quotes=tuple(leg_quotes),
            broker_takes_spreads=bool(getattr(self.broker, "supports_spreads", False)),
        )

    def _start_of_day_equity(self, account_ref: str, equity: Decimal, since: datetime) -> Decimal:
        snaps = self.journal.events(
            kind="equity_snapshot", account_ref=account_ref, since=since, limit=1
        )
        if snaps:
            return Decimal(snaps[0].payload["equity"])
        self.journal.record("equity_snapshot", {"equity": equity}, account_ref=account_ref)
        return equity

    @staticmethod
    def _market_day_start(now: datetime) -> datetime:
        local = now.astimezone(MARKET_TZ)
        return datetime.combine(local.date(), time(0), MARKET_TZ).astimezone(UTC)

    def _record_order(self, order: Order, ticket_id: str | None) -> bool:
        """Journal an order's new state. Repeats of the last journaled state are skipped, so a
        cancel of a filled order or a second sync never records the fill again; the check and
        the write are one transaction, so neither does a sync in another process at once."""
        records: list[tuple[str, dict[str, Any]]] = [("order", {"order": order})]
        if order.status is OrderStatus.FILLED:
            fill: dict[str, Any] = {
                "quantity": order.filled_quantity,
                "price": order.avg_fill_price,
            }
            if order.intent.legs:  # a spread: what each leg filled at, for results
                fill["legs"] = spread_fills(order)
            book = order.broker_payload.get("book_price")
            if book is not None:  # an exercise: what results book it at (see builtin.paper)
                fill["book_price"] = str(book)
            records.append(("fill", fill))
            event = order.broker_payload.get("option_event")
            if isinstance(event, dict) and event.get("kind") in EXPIRY_EVENTS:
                records.append((str(event["kind"]), dict(event)))
        return self.journal.record_order_if(
            order.order_id,
            records,
            account_ref=order.intent.account_ref,
            ticket_id=ticket_id,
            allow=lambda last: (
                last is None or last.payload["order"]["status"] != order.status.value
            ),
        )

    def _ticket_for(self, order_id: str) -> str | None:
        rows = self.journal.events(kind="order", order_id=order_id, limit=1)
        return rows[0].ticket_id if rows else None

    def _journaled_orders(self) -> dict[str, tuple[str, str | None]]:
        """Each journaled order's latest status and its ticket."""
        latest: dict[str, tuple[str, str | None]] = {}
        for event in self.journal.events(kind="order"):
            latest[event.order_id or ""] = (event.payload["order"]["status"], event.ticket_id)
        return latest
