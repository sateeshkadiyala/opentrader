"""Trade-tier tools. They go through the order gate; they never reach a broker directly."""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal
from typing import Any

from ..connectors.tools import instrument, to_jsonable
from ..core.models import OrderIntent, OrderType, Side, TimeInForce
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


def _price(value: float | None) -> Decimal | None:
    return None if value is None else Decimal(str(value))


def trade_tools(
    gate: OrderGate, account_ref: str, source: str = "agent"
) -> list[Callable[..., Any]]:
    """`source` is recorded on every proposal: agent in a chat, or the signal or job that
    started an unattended run."""

    @tool(Tier.TRADE)
    def propose_order(
        symbol: str,
        side: str,
        quantity: float,
        order_type: str = "market",
        limit_price: float | None = None,
        stop_price: float | None = None,
        stop_loss: float | None = None,
        take_profit: float | None = None,
        rationale: str = "",
    ) -> dict:
        """Place a stock order at the user's broker. Risk checks run first, then the user
        approves or declines a ticket in the terminal; an approved order is sent right away.

        Give a buy a stop_loss (and a take_profit if there is a target) whenever the user has
        one: the broker places them as soon as the buy fills and keeps them until one fills.
        To protect shares already held, sell with order_type stop and a stop_price.

        Args:
            symbol: Ticker symbol, for example AAPL.
            side: buy or sell.
            quantity: Number of shares.
            order_type: market, limit, or stop (sells only).
            limit_price: Required for limit orders, omitted otherwise.
            stop_price: Required for stop orders: sell if the price falls to this level.
            stop_loss: Buys only: sell all the shares if the price falls to this level.
            take_profit: Buys only: sell all the shares if the price rises to this level.
            rationale: One or two sentences on why, shown on the ticket and kept in the journal.
        """
        kind = OrderType(order_type.lower())
        if kind not in (OrderType.MARKET, OrderType.LIMIT, OrderType.STOP):
            raise ValueError("only market, limit and stop orders can be proposed for now")
        direction = Side(side.lower())
        if kind is OrderType.STOP and direction is not Side.SELL:
            raise ValueError("stop orders are for selling shares you hold")
        protective = kind is OrderType.STOP or stop_loss is not None or take_profit is not None
        intent = OrderIntent(
            account_ref,
            instrument(symbol),
            direction,
            Decimal(str(quantity)),
            kind,
            limit_price=_price(limit_price),
            stop_price=_price(stop_price),
            # Protective orders must outlive the day, or the position is bare tomorrow.
            time_in_force=TimeInForce.GTC if protective else TimeInForce.DAY,
            rationale=rationale,
            stop_loss=_price(stop_loss),
            take_profit=_price(take_profit),
            source=source,
        )
        return _result(gate.propose(intent))

    @tool(Tier.READ)
    def get_risk_limits(
        symbol: str | None = None,
        stop_loss: float | None = None,
        limit_price: float | None = None,
    ) -> dict:
        """The risk limits every order must pass, in dollars for this account right now. Give
        a symbol (and the stop-loss, and the limit price for a limit buy) to also get
        max_shares: the largest buy that passes the sizing checks, priced exactly as they will
        price it. Propose at most that many shares; a bigger proposal is blocked.

        Args:
            symbol: Ticker of a planned buy, for example NVDA.
            stop_loss: The planned buy's stop-loss price.
            limit_price: The planned buy's limit price; leave out for a market buy.
        """
        limits = gate.risk.limits
        equity = gate.broker.account().equity
        cents = Decimal("0.01")
        out: dict[str, Any] = {
            "account_equity": equity,
            "max_order_value": limits.max_order_notional,
            "max_position_value": (equity * limits.max_position_pct / 100).quantize(cents),
            "max_loss_at_stop": (equity * limits.max_risk_per_trade_pct / 100).quantize(cents),
            "stop_loss_required_on_buys": limits.require_stop_loss,
            "max_open_positions": limits.max_open_positions,
            "max_orders_per_day": limits.max_orders_per_day,
        }
        if symbol:
            probe = OrderIntent(
                account_ref,
                instrument(symbol),
                Side.BUY,
                Decimal(1),
                OrderType.LIMIT if limit_price is not None else OrderType.MARKET,
                limit_price=_price(limit_price),
                stop_loss=_price(stop_loss),
            )
            out["buy"] = gate.size_buy(probe)
        return out

    @tool(Tier.TRADE)
    def cancel_order(order_id: str) -> dict:
        """Cancel an open order. The user approves the cancel first.

        Args:
            order_id: The order's id, from get_orders or propose_order.
        """
        return to_jsonable(gate.cancel(order_id))

    return [propose_order, get_risk_limits, cancel_order]
