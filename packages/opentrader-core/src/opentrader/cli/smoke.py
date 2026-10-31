"""`smoke`: a real round trip on a paper account. Where `doctor` checks that each piece
answers, this uses them together the way a trade would: orders through the risk checks to
the broker and back, canceled at once, and one agent turn that reads a quote with a tool."""

from __future__ import annotations

import time
from collections.abc import Callable
from decimal import ROUND_DOWN, Decimal
from typing import Any

from ..core import Instrument, OrderIntent, OrderStatus, OrderType, Side
from ..core.models import Order
from ..core.ports import LooksUpOrders
from ..governance import OrderGate, is_live_ref
from ..governance.gate import TERMINAL
from ..journal import Journal
from ..runtime.engine import ToolRun
from .checks import Checkup
from .common import SetupError
from .desk import build_desk

CENT = Decimal("0.01")
# how far below the market the test buys rest, as a share of the limit-price band, so
# they pass the band check yet are unlikely to fill in the second they are open
BAND_SHARE = Decimal("0.6")
MODEL_ASK = (
    "This is an automated smoke test. What is the latest price of {symbol}? Look it up with "
    "your tools and answer in one sentence. Do not propose or place any orders."
)


def smoke(
    *,
    broker_ref: str,
    data_ref: str | None,
    data_dir: str | None,
    paper_state: str | None,
    risk_config: str | None,
    model: str | None,
    symbol: str = "SPY",
    skip_model: bool = False,
    wait: float = 15.0,
    check: Checkup | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Place a resting limit buy and a bracket buy for one share of `symbol` a little below
    the market on a paper account, see each at the broker and in the journal, and cancel
    them; then ask the model for the price. Never on a live account. Its journal is kept in
    memory, so the test orders stay out of results and challenges. `wait`: seconds to wait
    for a cancel to show at the broker."""
    check = check or Checkup()
    check.note(f"opentrader smoke test on {broker_ref}")
    if is_live_ref(broker_ref):
        check.fail("the smoke test places orders, so it runs on paper accounts only")
        return 2
    journal = Journal()
    tools_used: list[str] = []

    def on_event(kind: str, data: Any) -> None:
        if kind == "tool_end" and isinstance(data, ToolRun):
            tools_used.append(data.call.name)

    try:
        desk = build_desk(
            model=model,
            playbook_name=None,
            data_ref=data_ref,
            data_dir=data_dir,
            paper_state=paper_state,
            risk_config=risk_config,
            journal=journal,
            keeps_journal=False,
            broker_ref=broker_ref,
            token_budget=20_000,
            source="smoke",
            on_event=on_event,
            ask=lambda ticket: True,  # the test's own orders, canceled right away
            approver=lambda spec, call: False,  # the model may look, never order
            on_auto_approve=lambda ticket, rule: None,
        )
    except SetupError as exc:
        check.fail(str(exc))
        return 1
    gate = desk.gate
    if gate is None or desk.data is None:
        check.fail("no broker or market data opened; run `opentrader doctor` to see why")
        return 1
    if gate.broker.mode != "paper":
        check.fail(f"{broker_ref} is a live account; the smoke test runs on paper only")
        return 2
    gate.approved_by = "user:smoke"
    gate.standing = None
    placed: list[str] = []
    try:
        _orders(gate, symbol.upper(), check, placed, wait, sleep)
    finally:
        for order_id in placed:  # whatever happened above, nothing is left resting
            _cancel_quietly(gate, order_id)
    if skip_model:
        check.note(f"model {desk.model}: skipped")
    else:
        _model(desk, symbol.upper(), check, tools_used)
    if check.failed:
        check.note(f"{check.failed} problem{'s' if check.failed > 1 else ''} found")
        return 1
    check.note(
        "all good: orders reach the broker and come back"
        + ("" if skip_model else ", and the model reads quotes")
    )
    return 0


def _orders(
    gate: OrderGate,
    symbol: str,
    check: Checkup,
    placed: list[str],
    wait: float,
    sleep: Callable[[float], None],
) -> None:
    try:
        account = gate.broker.account()
        quote = gate.data.quote(Instrument(symbol))
    except Exception as exc:
        check.fail(f"account or quote: {type(exc).__name__}: {exc}")
        return
    price = quote.bid or quote.last or quote.ask
    if not price:
        check.fail(f"no price for {symbol}")
        return
    band = gate.limits_for(account.account_ref).price_band_pct
    limit = (price * (1 - band * BAND_SHARE / 100)).quantize(CENT, ROUND_DOWN)
    check.ok(f"quote {symbol} {price}; test buys rest at {limit}")
    plain = OrderIntent(
        account.account_ref,
        Instrument(symbol),
        Side.BUY,
        Decimal(1),
        OrderType.LIMIT,
        limit_price=limit,
        rationale="smoke test: a resting buy, canceled right away",
    )
    if not _round_trip(gate, plain, "limit buy", check, placed, wait, sleep):
        return
    bracket = OrderIntent(
        account.account_ref,
        Instrument(symbol),
        Side.BUY,
        Decimal(1),
        OrderType.LIMIT,
        limit_price=limit,
        stop_loss=(limit * Decimal("0.95")).quantize(CENT),
        take_profit=(limit * Decimal("1.05")).quantize(CENT),
        rationale="smoke test: a resting bracket buy, canceled right away",
    )
    _round_trip(gate, bracket, "bracket buy", check, placed, wait, sleep)


def _round_trip(
    gate: OrderGate,
    intent: OrderIntent,
    what: str,
    check: Checkup,
    placed: list[str],
    wait: float,
    sleep: Callable[[float], None],
) -> bool:
    """Propose, find it at the broker and in the journal, cancel, see it canceled."""
    try:
        result = gate.propose(intent)
    except Exception as exc:
        check.fail(f"{what}: sending failed: {type(exc).__name__}: {exc}")
        return False
    if result.outcome != "submitted" or result.order is None:
        why = "; ".join(f"{c.name}: {c.detail}" for c in result.report.failures)
        check.fail(f"{what} was {result.outcome}: {why or result.message}")
        return False
    order = result.order
    placed.append(order.order_id)
    if order.status is OrderStatus.REJECTED:
        reason = order.broker_payload.get("reason") or "no reason given"
        check.fail(f"{what}: the broker rejected it ({reason})")
        return False
    if order.status in TERMINAL:
        check.warn(
            f"{what} {order.order_id} was {order.status.value} at once (filled, the market "
            "moved?); it is 1 paper share"
        )
        return False
    listed = _listed(gate, order.order_id)
    if listed is None:
        check.fail(f"{what} {order.order_id} was accepted but isn't in the broker's orders")
        return False
    if not _journaled(gate.journal, order.order_id):
        check.fail(f"{what} {order.order_id} wasn't journaled")
        return False
    legs = [o for o in _all_orders(gate) if o.parent_id == order.order_id]
    has_legs = intent.stop_loss is not None
    shown = f", with {len(legs)} exit legs" if has_legs and legs else ""
    check.ok(
        f"{what} {order.order_id} reached the broker and the journal ({listed.status.value}{shown})"
    )
    try:
        gate.cancel(order.order_id)
    except Exception as exc:
        check.fail(
            f"{what} {order.order_id}: cancel failed: {type(exc).__name__}: {exc}; cancel it "
            "at the broker"
        )
        return False
    final = _settled(gate, order.order_id, wait, sleep)
    if final is None or final.status is not OrderStatus.CANCELED:
        state = final.status.value if final is not None else "missing"
        check.fail(f"{what} {order.order_id} is {state} after cancel; check it at the broker")
        return False
    placed.remove(order.order_id)
    check.ok(f"{what} {order.order_id} canceled")
    return True


def _journaled(journal: Journal, order_id: str) -> bool:
    return bool(journal.events(kind="order", order_id=order_id, limit=1))


def _all_orders(gate: OrderGate) -> list[Order]:
    try:
        return list(gate.broker.orders())
    except Exception:
        return []


def _listed(gate: OrderGate, order_id: str) -> Order | None:
    """The order as the broker has it: asked for directly where the broker can be (some
    leave a canceled order out of their listing), else found in the listing."""
    if isinstance(gate.broker, LooksUpOrders):
        try:
            return gate.broker.order(order_id)
        except Exception:
            pass
    return next((o for o in _all_orders(gate) if o.order_id == order_id), None)


def _settled(
    gate: OrderGate, order_id: str, wait: float, sleep: Callable[[float], None]
) -> Order | None:
    """The order once the broker shows it done, or as it last was after `wait` seconds."""
    order = _listed(gate, order_id)
    waited = 0.0
    while order is not None and order.status not in TERMINAL and waited < wait:
        sleep(1.0)
        waited += 1.0
        order = _listed(gate, order_id)
    return order


def _cancel_quietly(gate: OrderGate, order_id: str) -> None:
    try:
        gate.cancel(order_id)
    except Exception:
        pass


def _model(desk: Any, symbol: str, check: Checkup, tools_used: list[str]) -> None:
    try:
        result = desk.engine.run(desk.session, MODEL_ASK.format(symbol=symbol))
    except Exception as exc:
        check.fail(f"model {desk.model}: {type(exc).__name__}: {exc}")
        return
    if result.stop_reason != "answered":
        check.fail(f"model {desk.model} stopped without an answer ({result.stop_reason})")
        return
    if "get_quote" not in tools_used:
        check.warn(
            f"model {desk.model} answered without looking up the quote "
            f"(tools: {', '.join(tools_used) or 'none'}); try a larger model"
        )
        return
    answer = " ".join(result.text.split())
    check.ok(f"model {desk.model} looked up the quote and said: {answer[:160]}")
