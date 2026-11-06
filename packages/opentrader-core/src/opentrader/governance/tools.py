"""Trade-tier tools. They go through the order gate; they never reach a broker directly."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from decimal import Decimal
from typing import Any

from ..connectors.tools import instrument, to_jsonable
from ..core.models import AssetClass, OrderIntent, OrderType, Side, TimeInForce
from ..core.spreads import analyze, legs_from, side_of
from ..tools.registry import Tier, tool
from .gate import OrderGate, ProposalResult
from .live import LiveAccounts

# Trade tools whose approval happens inside the gate, after the risk checks.
GATE_APPROVED = frozenset({"propose_order", "propose_option_order", "propose_option_spread"})


def _result(res: ProposalResult) -> dict[str, Any]:
    out: dict[str, Any] = {
        "ticket_id": res.ticket_id,
        "outcome": res.outcome,
        "message": res.message,
    }
    if res.report.failures:
        out["failed_checks"] = {c.name: c.detail for c in res.report.failures}
    if res.review is not None:
        out["review"] = {"verdict": res.review.verdict, "reasons": list(res.review.reasons)}
    if res.order is not None:
        out["order"] = to_jsonable(res.order)
    return out


def _price(value: float | None) -> Decimal | None:
    return None if value is None else Decimal(str(value))


def stock_intent(
    account_ref: str,
    symbol: str,
    side: str,
    quantity: Decimal,
    order_type: str = "market",
    *,
    limit_price: Decimal | None = None,
    stop_price: Decimal | None = None,
    stop_loss: Decimal | None = None,
    take_profit: Decimal | None = None,
    time_in_force: TimeInForce | None = None,
    rationale: str = "",
    source: str = "agent",
) -> OrderIntent:
    """A stock or crypto order as `propose_order` builds it, for the agent and for the web
    UI's own order ticket alike. Raises ValueError for an order the tools don't take.

    A protective order (a stop, or a buy with a stop-loss or take-profit) and any crypto
    order is good until cancelled whatever `time_in_force` asks, so a position is never
    bare tomorrow; otherwise `time_in_force` (a day order by default) applies.

    A crypto stop is built as a stop order here; the gate sends it as a stop-limit sell, and
    places a crypto buy's stop-loss itself once the buy fills (see `OrderGate`)."""
    if instrument(symbol).option is not None:
        raise ValueError("that is an option contract; use propose_option_order")
    kind = OrderType(order_type.lower())
    if kind not in (OrderType.MARKET, OrderType.LIMIT, OrderType.STOP):
        raise ValueError("only market, limit and stop orders can be proposed for now")
    direction = Side(side.lower())
    inst = instrument(symbol)
    if inst.asset_class is AssetClass.CRYPTO and take_profit is not None:
        raise ValueError(
            "crypto takes no take-profit: there are no one-cancels-other orders for crypto, so "
            "a target and a stop would each hold the same coins. Give the buy a stop_loss, and "
            "sell at the target later with a limit order"
        )
    if kind is OrderType.STOP and direction is not Side.SELL:
        raise ValueError("stop orders are for selling shares you hold, or coins")
    protective = kind is OrderType.STOP or stop_loss is not None or take_profit is not None
    # Crypto never closes, so a day order has no day to end with; brokers take GTC.
    lasting = protective or inst.asset_class is AssetClass.CRYPTO
    return OrderIntent(
        account_ref,
        inst,
        direction,
        quantity,
        kind,
        limit_price=limit_price,
        stop_price=stop_price,
        # Protective orders must outlive the day, or the position is bare tomorrow.
        time_in_force=TimeInForce.GTC if lasting else (time_in_force or TimeInForce.DAY),
        rationale=rationale,
        stop_loss=stop_loss,
        take_profit=take_profit,
        source=source,
    )


def option_intent(
    account_ref: str,
    contract: str,
    side: str,
    contracts: int | Decimal,
    limit_price: Decimal,
    *,
    rationale: str = "",
    source: str = "agent",
) -> OrderIntent:
    """An option order as `propose_option_order` builds it: a day limit order for whole
    contracts. Raises ValueError for anything else."""
    inst = instrument(contract)
    if inst.option is None:
        raise ValueError(f"{contract!r} is not an option symbol like AAPL250117C00190000")
    if isinstance(contracts, bool) or int(contracts) != contracts or contracts < 1:
        raise ValueError("contracts must be a whole number, 1 or more")
    return OrderIntent(
        account_ref,
        inst,
        Side(side.lower()),
        Decimal(int(contracts)),
        OrderType.LIMIT,
        limit_price=limit_price,
        time_in_force=TimeInForce.DAY,  # brokers take options as day orders only
        rationale=rationale,
        source=source,
    )


def spread_intent(
    account_ref: str,
    buy: Sequence[str],
    sell: Sequence[str],
    spreads: int | Decimal,
    net_price: Decimal,
    *,
    rationale: str = "",
    source: str = "agent",
) -> OrderIntent:
    """A spread as `propose_option_spread` builds it: a day limit order for whole spreads at
    a net price, a debit or a credit as its legs make it (see `core.spreads`). Raises
    ValueError for legs that aren't a vertical or an iron condor, or a net price that can't
    make money."""
    if isinstance(buy, str) or isinstance(sell, str):
        raise ValueError("buy and sell are lists of OCC symbols, such as [AAPL250117C00190000]")
    if isinstance(spreads, bool) or int(spreads) != spreads or spreads < 1:
        raise ValueError("spreads must be a whole number, 1 or more")
    legs = legs_from(buy, sell)
    intent = OrderIntent(
        account_ref,
        legs[0].instrument,
        side_of(legs),
        Decimal(int(spreads)),
        OrderType.LIMIT,
        limit_price=net_price,
        time_in_force=TimeInForce.DAY,  # brokers take options as day orders only
        rationale=rationale,
        source=source,
        legs=legs,
    )
    analyze(intent)  # the net price must fit the legs
    return intent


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
        """Place a stock or crypto order at the user's broker. Risk checks run first, then the
        user approves or declines a ticket in the terminal; an approved order is sent right away.

        Give a buy a stop_loss (and a take_profit if there is a target) whenever the user has
        one: the broker places them as soon as the buy fills and keeps them until one fills.
        To protect shares already held, sell with order_type stop and a stop_price.

        Crypto is a pair such as BTC/USD (never a bare BTC, which is a stock ticker): market or
        limit orders, any time of day, in fractions such as 0.015. Crypto can't be sold short
        and takes no take_profit. A crypto stop (order_type stop, or a buy's stop_loss) goes
        to the broker as a stop-limit sell: once the price falls to the stop, a limit order a
        few percent below it is placed (crypto_stop_limit_pct in get_risk_limits). In a fast
        drop past that limit it may not fill, so the coins can stay unsold; say so to the
        user. A buy's stop_loss is placed once the buy fills, with no second approval.

        Args:
            symbol: Ticker symbol, for example AAPL, or a crypto pair such as BTC/USD.
            side: buy or sell.
            quantity: Number of shares, or of coins for crypto.
            order_type: market, limit, or stop (sells only).
            limit_price: Required for limit orders, omitted otherwise.
            stop_price: Required for stop orders: sell if the price falls to this level.
            stop_loss: Buys only: sell all the shares if the price falls to this level.
            take_profit: Buys only, not crypto: sell all the shares if the price rises to this
                level.
            rationale: One or two sentences on why, shown on the ticket and kept in the journal.
        """
        intent = stock_intent(
            account_ref,
            symbol,
            side,
            Decimal(str(quantity)),
            order_type,
            limit_price=_price(limit_price),
            stop_price=_price(stop_price),
            stop_loss=_price(stop_loss),
            take_profit=_price(take_profit),
            rationale=rationale,
            source=source,
        )
        return _result(gate.propose(intent))

    @tool(Tier.TRADE)
    def propose_option_order(
        contract: str,
        side: str,
        contracts: int,
        limit_price: float,
        rationale: str = "",
    ) -> dict:
        """Buy or sell an option contract at a limit price. Risk checks run first, then the
        user approves the ticket. Prices are per share: one contract is 100 shares, so a limit
        of 2.50 is $250 a contract.

        buy opens a long call or put (the whole premium can be lost), or buys back a short.
        sell closes a long, or writes a covered call (100 shares held per contract) or a
        cash-secured put (strike x 100 per contract set aside). Naked options are refused.
        Find contracts with get_option_chain; check max_contracts with get_risk_limits.

        Args:
            contract: The OCC symbol, for example AAPL250117C00190000.
            side: buy or sell.
            contracts: Number of contracts, a whole number.
            limit_price: Price per share, usually near the middle of the bid and ask.
            rationale: One or two sentences on why, shown on the ticket and kept in the journal.
        """
        intent = option_intent(
            account_ref,
            contract,
            side,
            contracts,
            Decimal(str(limit_price)),
            rationale=rationale,
            source=source,
        )
        return _result(gate.propose(intent))

    @tool(Tier.TRADE)
    def propose_option_spread(
        buy: list[str],
        sell: list[str],
        spreads: int,
        net_price: float,
        rationale: str = "",
    ) -> dict:
        """Open or close an option spread as one order: every leg fills together at a net
        price, or none does. Risk checks run first, then the user approves the ticket.

        A vertical is one call bought and one sold (or two puts), same expiry, different
        strikes. Buying the dearer leg (the lower call, the higher put) is a debit spread:
        it can lose the debit. Otherwise it is a credit spread: it can lose the distance
        between the strikes less the credit. An iron condor buys a put and sells a higher
        put, sells a call above that and buys a higher call, all one expiry, for a credit;
        it can lose the wider wing less the credit. Debit or credit follows from the legs.
        Each short leg is covered by its long leg, so no shares or cash-secured strike are
        needed. To close a spread, propose the same contracts the other way round (what was
        bought is sold). Find contracts with get_option_chain; the risk checks count the
        spread's max loss against max_loss_at_stop, max_order_value and max_long_premium.

        Args:
            buy: OCC symbols of the legs bought, for example ["AAPL250117C00190000"].
            sell: OCC symbols of the legs sold, for example ["AAPL250117C00200000"].
            spreads: Number of spreads, a whole number; each leg trades that many contracts.
            net_price: Net price per share, positive: the debit paid or the credit taken
                in, usually near the legs' mid prices netted. One spread is 100 shares.
            rationale: One or two sentences on why, shown on the ticket and kept in the journal.
        """
        intent = spread_intent(
            account_ref,
            buy,
            sell,
            spreads,
            Decimal(str(net_price)),
            rationale=rationale,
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
        price it. Propose at most that many shares; a bigger proposal is blocked. For an option
        contract (its OCC symbol and limit price) it gives max_contracts instead, and for a
        crypto pair max_quantity in coins.

        Args:
            symbol: Ticker of a planned buy, for example NVDA, an option contract, or a crypto
                pair such as BTC/USD.
            stop_loss: The planned buy's stop-loss price.
            limit_price: The planned buy's limit price; leave out for a market buy.
        """
        limits = gate.limits_for(account_ref)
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
        if gate.mode_for(account_ref) != "paper":
            on = LiveAccounts(gate.journal).get(account_ref) is not None
            out["live_account"] = (
                "real money; every order asks the user"
                if on
                else "real money, but live trading is not turned on: orders will be blocked"
            )
        if AssetClass.OPTION in limits.asset_classes:
            out["options"] = {
                "max_long_premium": (equity * limits.max_options_pct / 100).quantize(cents),
                "spreads": "a spread's max loss counts against max_loss_at_stop, "
                "max_order_value and max_long_premium",
                "covered_calls_and_cash_secured_puts": limits.allow_covered_options,
                "open_on_expiry_day": limits.allow_same_day_expiry,
            }
        else:
            out["options"] = "not allowed on this account"
        if AssetClass.CRYPTO in limits.asset_classes:
            out["crypto"] = {
                "max_crypto_value": (equity * limits.max_crypto_pct / 100).quantize(cents),
                "uses": "cash only, no margin",
                "crypto_stop_limit_pct": limits.crypto_stop_limit_pct,
                "stops": "stop-limit sells, the limit crypto_stop_limit_pct below the stop; "
                "max_loss_at_stop is measured to that limit, and in a fast drop past it the "
                "stop may not fill",
            }
        else:
            out["crypto"] = "not allowed on this account"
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

    tools = [propose_order, get_risk_limits, cancel_order]
    if AssetClass.OPTION in gate.risk.limits.asset_classes:
        tools[1:1] = [propose_option_order, propose_option_spread]
    return tools
