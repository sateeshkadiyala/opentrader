"""Paper broker: simulated fills against live quotes, so the whole order path runs with no money.

Rules, kept deliberately simple for phase 0:
- Market orders fill in full at the ask (buys) or bid (sells), falling back to the last price.
- Limit orders fill at the limit when marketable; otherwise they rest and are re-checked
  whenever the account is read. Stop orders are rejected for now.
- Cash only: no margin, no short selling. Orders that would need either are rejected.
- No fees or slippage.
State lives in memory, or in a JSON file when `state_path` is given.
"""

from __future__ import annotations

import dataclasses
import json
import uuid
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from ..connectors.descriptor import AuthField, ConnectorDescriptor, Mode, ValidationResult
from ..core.approval import ApprovedOrder
from ..core.models import (
    Account,
    AssetClass,
    Fill,
    Instrument,
    Order,
    OrderStatus,
    OrderType,
    Position,
    Side,
)
from ..core.ports import MarketDataPort, Port

DEFAULT_STARTING_CASH = Decimal("100000")


class PaperBroker:
    mode: Literal["paper", "live"] = "paper"

    def __init__(
        self,
        market_data: MarketDataPort,
        *,
        account_ref: str = "paper:main",
        starting_cash: Decimal = DEFAULT_STARTING_CASH,
        state_path: Path | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._data = market_data
        self._ref = account_ref
        self._clock = clock
        self._path = state_path
        self.cash = starting_cash
        self._positions: dict[str, tuple[Decimal, Decimal]] = {}  # symbol -> (qty, avg price)
        self._orders: dict[str, Order] = {}
        self.fills: list[Fill] = []
        if state_path and state_path.exists():
            self._load(state_path)

    # -- BrokerPort ------------------------------------------------------------------
    def account(self) -> Account:
        self._work_resting_orders()
        equity = self.cash + sum(
            (self._mark(sym) * qty for sym, (qty, _) in self._positions.items()), Decimal(0)
        )
        return Account(self._ref, "USD", self.cash, equity, self.cash)

    def positions(self) -> list[Position]:
        self._work_resting_orders()
        return [
            Position(self._ref, Instrument(sym), qty, avg, self._mark(sym) * qty)
            for sym, (qty, avg) in sorted(self._positions.items())
        ]

    def orders(self, status: OrderStatus | None = None) -> list[Order]:
        self._work_resting_orders()
        return [o for o in self._orders.values() if status is None or o.status is status]

    def submit(self, order: ApprovedOrder) -> Order:
        if not isinstance(order, ApprovedOrder):
            raise TypeError("PaperBroker.submit needs an ApprovedOrder from the governance layer")
        intent = order.intent
        new = Order(
            f"paper-{uuid.uuid4().hex[:12]}", intent, OrderStatus.OPEN, submitted_at=self._clock()
        )
        reason = self._reject_reason(intent)
        if reason:
            new = dataclasses.replace(
                new, status=OrderStatus.REJECTED, broker_payload={"reason": reason}
            )
        else:
            new = self._try_fill(new)
        self._orders[new.order_id] = new
        self._save()
        return new

    def cancel(self, order_id: str) -> Order:
        order = self._orders[order_id]
        if order.status is OrderStatus.OPEN:
            order = dataclasses.replace(order, status=OrderStatus.CANCELED)
            self._orders[order_id] = order
            self._save()
        return order

    # -- simulation ------------------------------------------------------------------
    def _reject_reason(self, intent: Any) -> str | None:
        if intent.instrument.asset_class is not AssetClass.EQUITY:
            return "paper broker trades US equities only in phase 0"
        if intent.order_type not in (OrderType.MARKET, OrderType.LIMIT):
            return f"{intent.order_type.value} orders are not simulated yet"
        if intent.side is Side.SELL:
            held = self._positions.get(intent.instrument.symbol, (Decimal(0), Decimal(0)))[0]
            if intent.quantity > held:
                return f"cannot sell {intent.quantity}; holding {held} (no short selling)"
        return None

    def _try_fill(self, order: Order) -> Order:
        intent = order.intent
        quote = self._data.quote(intent.instrument)
        touch = (quote.ask if intent.side is Side.BUY else quote.bid) or quote.last
        if touch is None:
            return order  # no price yet; rests until one arrives
        if intent.order_type is OrderType.LIMIT:
            limit = intent.limit_price
            marketable = touch <= limit if intent.side is Side.BUY else touch >= limit
            if not marketable:
                return order
            price = limit
        else:
            price = touch
        if intent.side is Side.BUY and price * intent.quantity > self.cash:
            return dataclasses.replace(
                order,
                status=OrderStatus.REJECTED,
                broker_payload={
                    "reason": f"insufficient cash: need {price * intent.quantity}, have {self.cash}"
                },
            )
        self._apply_fill(intent.instrument.symbol, intent.side, intent.quantity, price)
        fill = Fill(
            order.order_id, intent.instrument, intent.side, intent.quantity, price, self._clock()
        )
        self.fills.append(fill)
        return dataclasses.replace(
            order, status=OrderStatus.FILLED, filled_quantity=intent.quantity, avg_fill_price=price
        )

    def _apply_fill(self, symbol: str, side: Side, qty: Decimal, price: Decimal) -> None:
        held, avg = self._positions.get(symbol, (Decimal(0), Decimal(0)))
        if side is Side.BUY:
            self.cash -= price * qty
            new_qty = held + qty
            self._positions[symbol] = (new_qty, (held * avg + qty * price) / new_qty)
        else:
            self.cash += price * qty
            remaining = held - qty
            if remaining:
                self._positions[symbol] = (remaining, avg)
            else:
                del self._positions[symbol]

    def _work_resting_orders(self) -> None:
        changed = False
        for oid, order in list(self._orders.items()):
            if order.status is OrderStatus.OPEN:
                updated = self._try_fill(order)
                if updated is not order:
                    self._orders[oid] = updated
                    changed = True
        if changed:
            self._save()

    def _mark(self, symbol: str) -> Decimal:
        q = self._data.quote(Instrument(symbol))
        return q.last or q.bid or q.ask or self._positions[symbol][1]

    # -- persistence -----------------------------------------------------------------
    def _save(self) -> None:
        if not self._path:
            return
        from ..connectors.tools import to_jsonable

        state = {
            "cash": str(self.cash),
            "positions": {s: [str(q), str(a)] for s, (q, a) in self._positions.items()},
            "orders": [to_jsonable(o) for o in self._orders.values()],
        }
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=2))
        tmp.replace(self._path)

    def _load(self, path: Path) -> None:
        state = json.loads(path.read_text())
        self.cash = Decimal(state["cash"])
        self._positions = {s: (Decimal(q), Decimal(a)) for s, (q, a) in state["positions"].items()}
        # Order history is kept in the file for the user; only cash and positions are reloaded.


class PaperConnector:
    descriptor = ConnectorDescriptor(
        id="paper",
        title="Paper broker (simulated)",
        ports=frozenset({Port.BROKER}),
        asset_classes=frozenset({AssetClass.EQUITY}),
        modes=frozenset({"paper"}),
        auth_fields=(
            AuthField(
                "starting_cash", "Starting cash (USD)", required=False, help="Default 100000"
            ),
            AuthField("state_path", "File to keep the paper account in", required=False),
        ),
        description="Simulated fills against live quotes. No money moves.",
    )

    def validate(self, credentials: Mapping[str, str], mode: Mode) -> ValidationResult:
        return ValidationResult(ok=mode == "paper", identity="paper account")

    def open(self, credentials: Mapping[str, str], mode: Mode, **context: Any) -> PaperBroker:
        data = context.get("market_data")
        if data is None:
            raise ValueError("the paper broker needs a market_data adapter to price fills")
        path = credentials.get("state_path")
        return PaperBroker(
            data,
            starting_cash=Decimal(credentials.get("starting_cash") or DEFAULT_STARTING_CASH),
            state_path=Path(path).expanduser() if path else None,
        )
