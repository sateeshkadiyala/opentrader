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

Crypto has no plain stops and no brackets at the broker. A crypto stop goes as a stop-limit
sell, its limit risk.toml's crypto_stop_limit_pct below the stop. A crypto buy's stop-loss is
sent without the buy: once the buy has filled, `sync` places that stop-limit sell for the
coins it bought, as part of the approved buy (no second approval). Each step is a
`protective_stop` event on the buy's order (waiting, placing, then placed, failed or dropped),
so it is placed once, across restarts and processes, and a failure is journaled for the user.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from ..core.approval import Approval, issue, new_client_id
from ..core.crypto import floor_quantity, stop_limit_price
from ..core.models import (
    AssetClass,
    Order,
    OrderIntent,
    OrderStatus,
    OrderType,
    Side,
    TimeInForce,
)
from ..core.options import EXPIRY_EVENTS, SETTLEMENT_SOURCES
from ..core.ports import (
    BrokerPort,
    FindsOrders,
    LooksUpOrders,
    MarketDataPort,
    ReportsSettlements,
)
from ..core.spreads import spread_fills
from ..journal import Journal, JournalEvent
from .calendar import MARKET_TZ
from .live import LiveAccounts, is_live_ref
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
    protective_exit,
)
from .standing import StandingRule, StandingRules

TERMINAL = {OrderStatus.FILLED, OrderStatus.CANCELED, OrderStatus.REJECTED, OrderStatus.EXPIRED}
# A crypto buy's stop-loss being placed this long ago, with no outcome, was cut short.
PLACING_TIMEOUT = timedelta(minutes=2)
# How long after its buy filled a stop waits for coins to sell (a position listed late).
FREE_WAIT = timedelta(minutes=10)
# An approved order with no answer from the broker after this long is looked up by its
# client id (see `OrderGate.sync`); orders approved longer ago than UNCONFIRMED_FOR aren't.
SEND_GRACE = timedelta(minutes=2)
UNCONFIRMED_FOR = timedelta(days=3)


class SubmitUnknown(RuntimeError):
    """Sending an order failed and the broker couldn't be asked whether it arrived anyway, so
    it may be live. Nothing may send it again: the next sync looks it up."""


def _count(n: int, noun: str) -> str:
    return f"{n} {noun}" if n == 1 else f"{n} {noun}s"


def _num(value: Decimal) -> str:
    return format(value.normalize(), "f")


def _filled(last: JournalEvent | None) -> tuple[Decimal, Decimal | None]:
    """How much of an order its last journaled state had filled, and at what average."""
    if last is None:
        return Decimal(0), None
    o = last.payload["order"]
    avg = o.get("avg_fill_price")
    return Decimal(str(o.get("filled_quantity") or 0)), Decimal(str(avg)) if avg else None


def _part_price(order: Order, before: Decimal, before_avg: Decimal | None) -> Decimal | None:
    """The average price of what filled since `before`, from the order's running average."""
    avg = order.avg_fill_price
    if avg is None or before <= 0 or before_avg is None:
        return avg
    part = (avg * order.filled_quantity - before_avg * before) / (order.filled_quantity - before)
    return Decimal(format(part.quantize(Decimal("0.000001")).normalize(), "f"))  # no 1E+2


def _same_price(price: Decimal | None, journaled: Any) -> bool:
    try:
        return price is not None and price == Decimal(str(journaled))
    except ArithmeticError:
        return False


def stops_waiting(journal: Journal) -> bool:
    """Whether a crypto buy's stop-loss is still to be placed: its buy not done filling, or
    the stop being sent. Only a `sync` that sees the fill places it."""
    latest: dict[str, Any] = {}
    for event in journal.events(kind="protective_stop"):
        latest[event.order_id or ""] = event.payload.get("state")
    return any(state in ("waiting", "placing") for state in latest.values())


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
    team: str | None = None  # the team whose lead proposed it
    # where a buy's stop-loss sells at worst: its stop, or a crypto stop-limit's limit
    stop_exit: Decimal | None = None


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
        team: str | None = None,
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
        # set when the broker confirmed that the last order it failed to send never arrived
        self.refused = False
        # the inbox ticket being placed, if any: journaled with the approval so that a lost
        # answer found on a later sync settles that ticket too
        self.inbox_ticket: str | None = None
        self.reviewer = reviewer  # asked about each ticket when risk.toml turns it on
        self.team = team  # the team whose lead proposes here; on each proposal, for results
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
        self.refused = False
        self.sync()
        intent = self._shape(intent)
        ticket_id = f"t-{uuid.uuid4().hex[:10]}"
        account = intent.account_ref
        proposal: dict[str, Any] = {"intent": intent, "playbook": self.playbook}
        if self.team:
            proposal["team"] = self.team
        self.journal.record(
            "proposal",
            proposal,
            account_ref=account,
            ticket_id=ticket_id,
        )

        ctx = self._context(intent, replacing)
        engine = self._engine(ctx)
        ctx = engine.priced(ctx)  # the ticket and standing rules see what the checks priced
        report = engine.check(ctx)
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
            team=self.team,
            stop_exit=self._stop_exit(ctx),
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
        sent, plan = intent, None
        if intent.instrument.asset_class is AssetClass.CRYPTO and intent.stop_loss is not None:
            # no crypto brackets: the gate places the stop once the buy fills (see `sync`)
            plan = {
                "state": "waiting",
                "symbol": intent.instrument.symbol,
                "stop_price": intent.stop_loss,
                "limit_price": ticket.stop_exit,
                "approved_by": approved_by,
            }
            sent = replace(intent, stop_loss=None, take_profit=None)
        # journaled before it goes out, with what a lost answer needs to find it again
        client_id = new_client_id()
        approved: dict[str, Any] = {"approval": approval, "client_id": client_id}
        if plan is not None:
            approved["protect"] = plan
        if self.inbox_ticket is not None:
            approved["inbox"] = self.inbox_ticket
        self.journal.record("approval", approved, account_ref=account, ticket_id=ticket_id)
        try:
            order = self.broker.submit(issue(sent, approval, client_id))
        except Exception as exc:
            order = self._lost_answer(exc, client_id, account, ticket_id)
        self._record_order(order, ticket_id)
        message = f"order {order.status.value}"
        if rule is not None:
            message += f" (auto-approved by standing rule {rule.rule_id})"
        if plan is not None and order.status is not OrderStatus.REJECTED:
            self.journal.record(
                "protective_stop",
                plan,
                account_ref=account,
                ticket_id=ticket_id,
                order_id=order.order_id,
            )
            self._protect([order], only=order.order_id)
            message += self._protection_words(order.order_id)
        return ProposalResult(ticket_id, "submitted", report, order, message, approved_by, review)

    def _lost_answer(self, exc: Exception, client_id: str, account: str, ticket_id: str) -> Order:
        """Sending failed: the order the broker took anyway, when it can be asked and has it
        (the answer was lost, not the order). When it has none, the error is journaled and
        raised, with `refused` set: nothing went out. Otherwise (the broker couldn't be asked,
        or can't look orders up at all) it is raised as `SubmitUnknown`."""
        msg = f"{type(exc).__name__}: {exc}"
        if not isinstance(self.broker, FindsOrders):
            self.journal.record(
                "order_error",
                {"error": msg, "unknown": True},
                account_ref=account,
                ticket_id=ticket_id,
            )
            raise SubmitUnknown(
                f"{msg}; this broker can't be asked whether the order arrived, so it may be "
                "live: check the broker's own orders before placing it again"
            ) from exc
        try:
            found = self.broker.find(client_id)
        except Exception:
            self.journal.record(
                "order_error",
                {"error": msg, "unknown": True},
                account_ref=account,
                ticket_id=ticket_id,
            )
            raise SubmitUnknown(
                f"{msg}; the broker couldn't be asked whether the order arrived, so it "
                "may be live: opentrader looks it up on the next sync and won't send it "
                "again"
            ) from exc
        if found is not None:
            return found
        self.journal.record("order_error", {"error": msg}, account_ref=account, ticket_id=ticket_id)
        self.refused = True
        raise exc

    def _unconfirmed(self, account_ref: str) -> None:
        """Look up approved orders the broker never answered for (the process stopped while
        sending, or the connection dropped and the broker couldn't be asked), by their client
        id, once: journaled as found, with a crypto buy's stop plan, or as `order_checked`
        when the broker has none. Orders still being sent (SEND_GRACE) are left alone, and
        only this broker's account is asked about."""
        if not isinstance(self.broker, FindsOrders):
            return
        now = self._clock()
        since = now - UNCONFIRMED_FOR
        answered = {
            e.ticket_id
            for kind in ("order", "order_checked", "order_error")
            for e in self.journal.events(kind=kind, since=since, account_ref=account_ref)
            if not e.payload.get("unknown")  # an error that left it unknown isn't an answer
        }
        for approved in self.journal.events(kind="approval", since=since, account_ref=account_ref):
            client_id = approved.payload.get("client_id")
            if not client_id or approved.ticket_id in answered or now - approved.ts < SEND_GRACE:
                continue
            try:
                found = self.broker.find(client_id)
            except Exception:
                continue  # the broker can't be asked now: tried again on the next sync
            account = approved.account_ref
            if found is None:
                self.journal.record(
                    "order_checked",
                    {"client_id": client_id, "found": False},
                    account_ref=account,
                    ticket_id=approved.ticket_id,
                )
                if approved.payload.get("inbox"):  # never sent: the ticket is free again
                    self.journal.record("inbox_released", {}, ticket_id=approved.payload["inbox"])
                continue
            self._record_order(found, approved.ticket_id)
            if approved.payload.get("inbox"):
                self.journal.record(
                    "inbox_resolved",
                    {
                        "status": "approved",
                        "by": approved.payload["approval"]["approved_by"],
                        "note": f"placed as {approved.ticket_id} (found on the broker later)",
                    },
                    ticket_id=approved.payload["inbox"],
                )
            plan = approved.payload.get("protect")
            if plan and found.status is not OrderStatus.REJECTED:
                self.journal.record(
                    "protective_stop",
                    plan,
                    account_ref=account,
                    ticket_id=approved.ticket_id,
                    order_id=found.order_id,
                )

    def cancel(self, order_id: str) -> Order:
        order = self.broker.cancel(order_id)
        self._record_order(order, self._ticket_for(order_id))
        return order

    def sync(self) -> list[Order]:
        """Journal status changes of orders that were still open, such as resting limit fills,
        and the stop-loss and take-profit legs a broker places once a bracketed buy fills.
        Orders the broker books for a contract at expiry (linked to the last order on it) are
        journaled the same way, with an `option_exercise`, `option_assignment` or
        `option_expired` event saying what happened. Approved orders the broker never
        answered for are looked up first (see `_unconfirmed`), so none is lost or sent twice.

        Also takes the day's opening equity snapshot, the daily-loss baseline, the first time it
        runs each market day. The CLI calls this when a session starts and after every turn.
        """
        account = self.broker.account()
        self._start_of_day_equity(
            account.account_ref, account.equity, self._market_day_start(self._clock())
        )
        self._unconfirmed(account.account_ref)
        known = self._journaled_orders()
        if not known:
            return []
        changed = []
        orders = self.broker.orders()
        # a crypto buy's stop, placed by `_protect`: the broker doesn't know it is linked
        parents = {
            str(e.payload.get("stop_order_id")): buy_id
            for buy_id, e in self._protection_plans().items()
            if e.payload.get("state") == "placed"
        }
        for order in orders:
            if order.parent_id is None and order.order_id in parents:
                order = replace(order, parent_id=parents[order.order_id])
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
        unlisted = self._unlisted(account.account_ref, orders)
        settled = self._settled(account.account_ref)
        changed = changed + unlisted + settled
        self._stops_after_settlement(account.account_ref, changed)
        return changed + self._protect(orders)

    def _settled(self, account_ref: str) -> list[Order]:
        """What a broker that settles contracts itself reports (see `ReportsSettlements`),
        journaled for the contracts opentrader opened: linked to the last order on each, the
        share order first, then the contract's with its `option_event`."""
        if not isinstance(self.broker, ReportsSettlements):
            return []
        try:
            reported = self.broker.settlements()
        except Exception:
            return []  # the broker can't be read now: tried again on the next sync
        if not reported:
            return []
        opened: dict[str, tuple[str, str | None]] = {}  # contract: last order on it, ticket
        for event in self.journal.events(kind="order", account_ref=account_ref):
            intent = event.payload["order"]["intent"]
            if intent.get("source") in SETTLEMENT_SOURCES:
                continue
            symbols = [intent["instrument"]["symbol"]]
            symbols += [leg["instrument"]["symbol"] for leg in intent.get("legs") or ()]
            for symbol in symbols:
                opened[symbol] = (event.order_id or "", event.ticket_id)
        changed = []
        for order in sorted(reported, key=lambda o: "option_event" in o.broker_payload):
            found = opened.get(str(order.broker_payload.get("contract")))
            if found is None:
                continue  # a contract opened outside opentrader: the broker's own business
            parent_id, ticket_id = found
            order = replace(order, parent_id=parent_id)
            if self._record_order(order, ticket_id):
                changed.append(order)
        return changed

    def _stops_after_settlement(self, account_ref: str, changed: Sequence[Order]) -> None:
        """After an exercise or assignment moved shares, the stops on them: canceled when
        the shares are all gone (called away, say), so none sells shares no longer held,
        which would open a short; said when they would sell more than is left, or when
        shares arrived with no stop. Each is journaled as `settlement_stops`, for alerts."""
        moved: dict[str, tuple[Decimal, str]] = {}  # underlying: shares moved, what happened
        for order in changed:
            event = order.broker_payload.get("option_event")
            if not isinstance(event, dict) or event.get("kind") not in EXPIRY_EVENTS:
                continue
            try:
                shares = Decimal(str(event.get("shares") or 0))
            except ArithmeticError:
                continue
            if shares:
                moved[str(event["underlying"])] = (shares, str(event.get("message") or ""))
        if not moved:
            return
        try:
            positions = self.broker.positions()
            orders = self.broker.orders()
        except Exception:
            return  # the broker can't be read now; the desk still shows shares without a stop
        waiting = {o.order_id for o in orders if o.status not in TERMINAL}
        for symbol, (shares, what) in moved.items():
            held = sum((p.quantity for p in positions if p.instrument.symbol == symbol), Decimal(0))
            stops = [
                o
                for o in orders
                if o.intent.instrument.symbol == symbol
                and o.intent.side is Side.SELL
                and o.intent.order_type in (OrderType.STOP, OrderType.STOP_LIMIT)
                and o.status not in TERMINAL
                # a bracket's stop waits with its buy: it guards shares not bought yet
                and o.parent_id not in waiting
            ]
            selling = sum((o.intent.quantity - o.filled_quantity for o in stops), Decimal(0))
            canceled, failed = [], []
            if held <= 0 and stops:
                for stop in stops:
                    try:
                        self.cancel(stop.order_id)
                        canceled.append(stop.order_id)
                    except Exception as exc:
                        failed.append(f"{stop.order_id} ({type(exc).__name__}: {exc})")
                message = (
                    f"{what}. No {symbol} is left, so its "
                    f"{_count(len(canceled), 'stop')} {'was' if len(canceled) == 1 else 'were'}"
                    f" canceled: {'it' if len(canceled) == 1 else 'they'} would have sold "
                    "shares you no longer hold."
                )
                if failed:
                    message += f" Couldn't cancel {', '.join(failed)}: cancel it at the broker."
            elif held > 0 and selling > held:
                message = (
                    f"{what}. {_num(held)} {symbol} are left, but stops would sell "
                    f"{_num(selling)}: change them on the symbol's page."
                )
            elif held > 0 and shares > 0 and not stops:
                message = (
                    f"{what}. The {_num(held)} {symbol} held have no stop: add one on the "
                    "symbol's page if you want one."
                )
            else:
                continue
            self.journal.record(
                "settlement_stops",
                {"symbol": symbol, "message": message, "canceled": canceled, "failed": failed},
                account_ref=account_ref,
            )

    def _unlisted(self, account_ref: str, orders: Sequence[Order]) -> list[Order]:
        """This account's orders still open in the journal that the broker's listing left
        out (it lists only recent ones), asked for one by one where the broker can say."""
        if not isinstance(self.broker, LooksUpOrders):
            return []
        listed = {o.order_id for o in orders}
        known: dict[str, tuple[str, str | None]] = {}
        for event in self.journal.events(kind="order", account_ref=account_ref):
            known[event.order_id or ""] = (event.payload["order"]["status"], event.ticket_id)
        changed = []
        for order_id, (status, ticket_id) in known.items():
            if OrderStatus(status) in TERMINAL or order_id in listed:
                continue
            try:
                order = self.broker.order(order_id)
            except Exception:
                continue  # the broker can't be asked now: tried again on the next sync
            if order is not None and self._record_order(order, ticket_id):
                changed.append(order)
        return changed

    def check(self, intent: OrderIntent, *, replacing: Sequence[str] = ()) -> Ticket:
        """The ticket `propose` would show for `intent` right now, with every risk check and
        the reviewer's verdict (when the checks pass and the reviewer is on), but nothing
        journaled, approved or sent: for a screen that shows the user the ticket before they
        approve it. `propose` runs every check again when they do; pass it the ticket's
        review to use that verdict again."""
        intent = self._shape(intent)
        ctx = self._context(intent, replacing)
        engine = self._engine(ctx)
        ctx = engine.priced(ctx)
        report = engine.check(ctx)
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
            team=self.team,
            stop_exit=self._stop_exit(ctx),
        )
        if not report.passed:
            return ticket
        return replace(ticket, review=self._review(ticket, ctx, replacing, None))

    # -- crypto stops ----------------------------------------------------------------
    def _shape(self, intent: OrderIntent) -> OrderIntent:
        """A crypto stop as brokers take it: a GTC stop-limit sell, its limit
        crypto_stop_limit_pct below the stop. Every other order is left as it is."""
        if (
            intent.instrument.asset_class is not AssetClass.CRYPTO
            or intent.order_type is not OrderType.STOP
            or intent.stop_price is None
        ):
            return intent
        pct = self.limits_for(intent.account_ref).crypto_stop_limit_pct
        return replace(
            intent,
            order_type=OrderType.STOP_LIMIT,
            limit_price=stop_limit_price(intent.stop_price, pct),
            time_in_force=TimeInForce.GTC,
        )

    def _stop_exit(self, ctx: RiskContext) -> Decimal | None:
        if ctx.intent.stop_loss is None or ctx.intent.side is not Side.BUY:
            return None
        return protective_exit(ctx, self._engine(ctx).limits)

    def _protection_plans(self) -> dict[str, JournalEvent]:
        """The latest `protective_stop` event of each crypto buy with a stop-loss, by the
        buy's order id."""
        latest: dict[str, JournalEvent] = {}
        for event in self.journal.events(kind="protective_stop"):
            latest[event.order_id or ""] = event
        return latest

    def _protect(self, orders: Sequence[Order], only: str | None = None) -> list[Order]:
        """Place the stop-loss of each crypto buy in `orders` that is done filling (a partial
        fill waits for the rest), for the coins it bought. Returns the stops placed. `only`:
        the one buy `orders` is about, when they are not the broker's whole listing, so no
        other buy's stop is judged missing from them."""
        placed = []
        listed = {o.order_id: o for o in orders}
        for buy_id, event in self._protection_plans().items():
            if only is not None and buy_id != only:
                continue
            state = event.payload.get("state")
            if state == "placing":
                if self.journal.clock() - event.ts > PLACING_TIMEOUT:
                    self._placing_cut_short(event, orders)
                continue
            buy = listed.get(buy_id)
            if state != "waiting" or buy is None or buy.status not in TERMINAL:
                continue
            if buy.filled_quantity <= 0:
                why = f"the buy was {buy.status.value} with nothing filled"
                self._protection_step(event, "dropped", reason=why)
            else:
                try:
                    quantity, why = self._free_to_protect(buy)
                except Exception:
                    continue  # the broker can't be read now: tried again on the next sync
                if quantity <= 0:
                    # the position may not be listed yet just after the fill; past
                    # FREE_WAIT the user hears of it
                    fills = self.journal.events(kind="fill", order_id=buy_id, limit=1)
                    since = fills[0].ts if fills else self.journal.clock()
                    if self.journal.clock() - since > FREE_WAIT:
                        self._protection_step(event, "failed", error=why)
                elif self._protection_step(event, "placing"):  # False: another process has it
                    stop = self._place_stop(buy, event, quantity)
                    if stop is not None:
                        placed.append(stop)
        return placed

    def _free_to_protect(self, buy: Order) -> tuple[Decimal, str]:
        """How much of what `buy` filled a stop can sell now, and why it is none when it is:
        other open sells hold coins too, and a fee taken in coins can leave fewer than the
        buy filled."""
        symbol = buy.intent.instrument.symbol
        held = sum(
            (x.quantity for x in self.broker.positions() if x.instrument.symbol == symbol),
            Decimal(0),
        )
        selling = sum(
            (
                o.intent.quantity - o.filled_quantity
                for o in self.broker.orders()
                if o.intent.instrument.symbol == symbol
                and o.intent.side is Side.SELL
                and o.status not in TERMINAL
            ),
            Decimal(0),
        )
        free = floor_quantity(min(buy.filled_quantity, held - selling))
        return free, f"no {symbol} is free to sell: {held:f} held, {selling:f} on open sells"

    def _place_stop(self, buy: Order, event: JournalEvent, quantity: Decimal) -> Order | None:
        """Send a filled crypto buy's stop-loss as a stop-limit sell for `quantity`, approved
        with the buy. Every outcome is journaled; a failure as `failed`, for the user."""
        p = event.payload
        inst = buy.intent.instrument
        try:
            intent = OrderIntent(
                buy.intent.account_ref,
                inst,
                Side.SELL,
                quantity,
                OrderType.STOP_LIMIT,
                limit_price=Decimal(str(p["limit_price"])),
                stop_price=Decimal(str(p["stop_price"])),
                time_in_force=TimeInForce.GTC,
                rationale=f"The stop-loss of buy {buy.order_id}, placed once it filled.",
                source="protective",
            )
            approval = Approval(
                str(p.get("approved_by") or self.approved_by),
                self._clock(),
                (),
                f"the stop-loss approved with buy {buy.order_id} (ticket {event.ticket_id})",
            )
            stop = self.broker.submit(issue(intent, approval))
        except Exception as exc:
            self._protection_step(event, "failed", "placing", error=f"{type(exc).__name__}: {exc}")
            return None
        stop = replace(stop, parent_id=buy.order_id)
        self._record_order(stop, event.ticket_id)
        if stop.status is OrderStatus.REJECTED:
            why = str(stop.broker_payload.get("reason") or "the broker rejected it")
            self._protection_step(
                event, "failed", "placing", error=why, stop_order_id=stop.order_id
            )
            return None
        self._protection_step(
            event, "placed", "placing", stop_order_id=stop.order_id, quantity=quantity
        )
        return stop

    def _placing_cut_short(self, event: JournalEvent, orders: Sequence[Order]) -> None:
        """A stop left `placing` (the process stopped mid-send): placed if the broker lists
        it, else failed. It is never sent again, so it can't be placed twice."""
        p = event.payload
        found = next(
            (
                o
                for o in orders
                if o.intent.instrument.symbol == p.get("symbol")
                and o.intent.side is Side.SELL
                and o.intent.order_type is OrderType.STOP_LIMIT
                # as numbers: a broker may list 55860.00 as 55860
                and _same_price(o.intent.stop_price, p.get("stop_price"))
                and _same_price(o.intent.limit_price, p.get("limit_price"))
                and not self.journal.events(kind="order", order_id=o.order_id, limit=1)
            ),
            None,
        )
        if found is None:
            self._protection_step(
                event,
                "failed",
                "placing",
                error="cut short while it was being placed; check the broker for the stop "
                "before adding one",
            )
            return
        self._record_order(replace(found, parent_id=event.order_id), event.ticket_id)
        self._protection_step(
            event,
            "placed",
            "placing",
            stop_order_id=found.order_id,
            quantity=found.intent.quantity,
        )

    def _protection_step(
        self, event: JournalEvent, state: str, expect: str = "waiting", **extra: Any
    ) -> bool:
        """Journal the next state of a buy's stop-loss, only if its latest state is still
        `expect`, in one write-locked transaction; False when another process moved it."""
        buy_id = event.order_id

        def still() -> bool:
            last = self.journal.events(
                kind="protective_stop", order_id=buy_id, newest_first=True, limit=1
            )
            return bool(last) and last[0].payload.get("state") == expect

        keep = ("symbol", "stop_price", "limit_price", "approved_by")
        payload = {k: event.payload[k] for k in keep if k in event.payload}
        payload |= {"state": state, **extra}
        recorded = self.journal.record_when(
            "protective_stop",
            payload,
            account_ref=event.account_ref,
            ticket_id=event.ticket_id,
            order_id=buy_id,
            allow=still,
        )
        return recorded is not None

    def _protection_words(self, buy_id: str) -> str:
        """Where a crypto buy's stop-loss stands, for the proposal's message."""
        event = self._protection_plans().get(buy_id)
        if event is None:
            return ""
        p = event.payload
        stop = f"a stop-limit sell, stop {p['stop_price']} and limit {p['limit_price']}"
        state = p.get("state")
        if state == "placed":
            return (
                f"; its stop-loss is placed as {stop} (it may not fill in a fast drop past "
                "the limit)"
            )
        if state == "failed":
            return f"; WARNING: its stop-loss ({stop}) was not placed: {p.get('error')}"
        return f"; its stop-loss goes in as {stop} once the buy fills"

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

    def mode_for(self, account_ref: str) -> Literal["paper", "live"]:
        """Whether orders on this account are real money. Live if the broker says so *or* the
        account ref names a live account: an adapter's own word that it is paper is never
        enough to skip `live enable`, the live caps and the asking."""
        if self.broker.mode != "paper" or is_live_ref(account_ref):
            return "live"
        return "paper"

    def limits_for(self, account_ref: str) -> RiskLimits:
        """The limits an order on this account is checked against."""
        if self.mode_for(account_ref) != "paper":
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
        mode = self.mode_for(intent.account_ref)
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
        """Journal an order's new state, and a `fill` for what filled since the last one: the
        whole order when it fills at once, or each part of a partial fill (an order canceled
        or expired part filled included). Repeats of the last journaled state are skipped, so
        a cancel of a filled order or a second sync never records the fill again; the check
        and the write are one transaction, so neither does a sync in another process at once.
        A spread's fill is journaled once it is done filling (part filled, too), with each
        leg's fills."""

        def records(last: JournalEvent | None) -> list[tuple[str, dict[str, Any]]]:
            out: list[tuple[str, dict[str, Any]]] = [("order", {"order": order})]
            before, before_avg = _filled(last)
            if order.intent.legs:
                # booked once it is done filling: in full, or canceled or expired part filled
                if order.status in TERMINAL and order.filled_quantity > before:
                    fill: dict[str, Any] = {
                        "quantity": order.filled_quantity,
                        "price": order.avg_fill_price,
                        "legs": spread_fills(order),  # what each leg filled at, for results
                    }
                    if order.status is not OrderStatus.FILLED:
                        fill["partial"] = True
                    if order.filled_at is not None:
                        fill["filled_at"] = order.filled_at
                    out.append(("fill", fill))
                return out
            if order.filled_quantity > before:
                quantity = order.filled_quantity - before
                fill = {"quantity": quantity, "price": _part_price(order, before, before_avg)}
                if order.status is not OrderStatus.FILLED:
                    fill["partial"] = True
                if order.filled_at is not None:
                    fill["filled_at"] = order.filled_at
                book = order.broker_payload.get("book_price")
                if book is not None:  # an exercise: what results book it at (builtin.paper)
                    fill["book_price"] = str(book)
                out.append(("fill", fill))
            event = order.broker_payload.get("option_event")
            if (
                order.status is OrderStatus.FILLED
                and isinstance(event, dict)
                and event.get("kind") in EXPIRY_EVENTS
            ):
                out.append((str(event["kind"]), dict(event)))
            return out

        def changed(last: JournalEvent | None) -> bool:
            if last is None:
                return True
            return (
                last.payload["order"]["status"] != order.status.value
                or order.filled_quantity > _filled(last)[0]
            )

        return self.journal.record_order_if(
            order.order_id,
            records,
            account_ref=order.intent.account_ref,
            ticket_id=ticket_id,
            allow=changed,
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
