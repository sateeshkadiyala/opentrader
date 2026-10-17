"""Trade-tier tools. They go through the order gate; they never reach a broker directly."""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal
from typing import Any

from ..connectors.tools import instrument, to_jsonable
from ..core.models import OrderIntent, OrderType, Side
from ..tools.registry import Tier, tool
from .gate import OrderGate, ProposalResult

# Trade tools whose approval happens inside the gate, after the risk checks.
GATE_APPROVED = frozenset({"propose_order"})


def _result(res: ProposalResult) -> dict[str, Any]:
    out: dict[str, Any] = {
        "ticket_id": res.ticket_id,
        "outcome": res.outcome,
        "message": res.message,
    }
    if res.report.failures:
        out["failed_checks"] = {c.name: c.detail for c in res.report.failures}
    if res.order is not None:
        out["order"] = to_jsonable(res.order)
    return out


def trade_tools(gate: OrderGate, account_ref: str) -> list[Callable[..., Any]]:
    @tool(Tier.TRADE)
    def propose_order(
        symbol: str,
        side: str,
        quantity: float,
        order_type: str = "market",
        limit_price: float | None = None,
        rationale: str = "",
    ) -> dict:
        """Place a stock order at the user's broker. Risk checks run first, then the user
        approves or declines a ticket in the terminal; an approved order is sent right away.

        Args:
            symbol: Ticker symbol, for example AAPL.
            side: buy or sell.
            quantity: Number of shares.
            order_type: market or limit.
            limit_price: Required for limit orders, omitted for market orders.
            rationale: One or two sentences on why, shown on the ticket and kept in the journal.
        """
        kind = OrderType(order_type.lower())
        if kind not in (OrderType.MARKET, OrderType.LIMIT):
            raise ValueError("only market and limit orders can be proposed for now")
        intent = OrderIntent(
            account_ref,
            instrument(symbol),
            Side(side.lower()),
            Decimal(str(quantity)),
            kind,
            limit_price=Decimal(str(limit_price)) if limit_price is not None else None,
            rationale=rationale,
        )
        return _result(gate.propose(intent))

    @tool(Tier.TRADE)
    def cancel_order(order_id: str) -> dict:
        """Cancel an open order. The user approves the cancel first.

        Args:
            order_id: The order's id, from get_orders or propose_order.
        """
        return to_jsonable(gate.cancel(order_id))

    return [propose_order, cancel_order]
