"""Paper broker: simulated fills against live quotes, so the whole order path runs with no money.

Rules, kept deliberately simple for phase 0:
- Market orders fill in full at the ask (buys) or bid (sells), falling back to the last price.
- Limit orders fill at the limit when marketable; otherwise they rest and are re-checked
  whenever the account is read. Sell stops rest until the price falls to the stop, then fill
  at the bid like a market order. Buy stops and stop-limits are rejected.
- Brackets: when a buy with a stop-loss or take-profit fills, a sell stop and a sell limit
  are placed for the same shares. When either fills the other is canceled, and the pair
  reserves the shares once.
- Cash only: no margin, no short selling. Orders that would need either are rejected, and
  resting orders count: open buys reserve cash (buying power is cash minus that reserve) and
  open sells reserve shares. Both are checked again when a resting order fills.
- No fees or slippage.
State lives in memory, or in a JSON file when `state_path` is given. The file keeps cash,
positions, orders and fills, so resting orders survive a restart.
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
    OptionDetails,
    OptionRight,
    Order,
    OrderIntent,
    OrderStatus,
    OrderType,
    Position,
    Quote,
    Side,
    TimeInForce,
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
        return Account(self._ref, "USD", self.cash, equity, self.cash - self._reserved_cash())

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
        self._after(new)
        self._save()
        return new

    def cancel(self, order_id: str) -> Order:
        if order_id not in self._orders:
            raise KeyError(f"no paper order {order_id!r}")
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
        if intent.order_type is OrderType.STOP and intent.side is Side.BUY:
            return "buy stop orders are not simulated yet"
        if intent.order_type not in (OrderType.MARKET, OrderType.LIMIT, OrderType.STOP):
            return f"{intent.order_type.value} orders are not simulated yet"
        if intent.side is Side.SELL:
            free = self._held(intent.instrument.symbol) - self._reserved_shares(
                intent.instrument.symbol
            )
            if intent.quantity > free:
                return (
                    f"cannot sell {intent.quantity}; {free} shares are free after open sell "
                    "orders, protective stops included (no short selling)"
                )
        elif intent.order_type is OrderType.LIMIT:
            cost = intent.limit_price * intent.quantity
            available = self.cash - self._reserved_cash()
            if cost > available:
                return f"insufficient buying power: need {cost}, have {available}"
        return None

    def _held(self, symbol: str) -> Decimal:
        return self._positions.get(symbol, (Decimal(0), Decimal(0)))[0]

    def _open(self, side: Side, exclude: str | None = None) -> list[Order]:
        return [
            o
            for o in self._orders.values()
            if o.status is OrderStatus.OPEN and o.intent.side is side and o.order_id != exclude
        ]

    def _reserved_cash(self, exclude: str | None = None) -> Decimal:
        return sum(
            (
                o.intent.limit_price * o.intent.quantity
                for o in self._open(Side.BUY, exclude)
                if o.intent.limit_price is not None
            ),
            Decimal(0),
        )

    def _reserved_shares(self, symbol: str, exclude: Order | None = None) -> Decimal:
        """Shares held back by open sells. The two legs of a bracket can't both fill, so
        they count once; `exclude` leaves out an order and its other leg."""
        groups: dict[str, Decimal] = {}
        for o in self._open(Side.SELL):
            if o.intent.instrument.symbol != symbol:
                continue
            key = _group(o)
            if exclude is not None and key == _group(exclude):
                continue
            groups[key] = max(groups.get(key, Decimal(0)), o.intent.quantity)
        return sum(groups.values(), Decimal(0))

    def _try_fill(self, order: Order) -> Order:
        intent = order.intent
        try:
            quote = self._data.quote(intent.instrument)
        except Exception:
            return order  # no price right now; the order keeps resting
        touch = _touch(quote, intent.side)
        if touch is None:
            return order  # no price yet; rests until one arrives
        if intent.order_type is OrderType.LIMIT:
            limit = intent.limit_price
            marketable = touch <= limit if intent.side is Side.BUY else touch >= limit
            if not marketable:
                return order
            price = limit
        elif intent.order_type is OrderType.STOP:
            if touch > intent.stop_price:
                return order  # not triggered yet
            price = touch
        else:
            price = touch
        reason = None
        if intent.side is Side.BUY:
            available = self.cash - self._reserved_cash(exclude=order.order_id)
            if price * intent.quantity > available:
                reason = f"insufficient cash: need {price * intent.quantity}, have {available}"
        else:
            free = self._held(intent.instrument.symbol) - self._reserved_shares(
                intent.instrument.symbol, exclude=order
            )
            if intent.quantity > free:
                reason = f"cannot sell {intent.quantity}; holding {free} (no short selling)"
        if reason:
            return dataclasses.replace(
                order, status=OrderStatus.REJECTED, broker_payload={"reason": reason}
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

    def _after(self, order: Order) -> None:
        """Bracket bookkeeping once an order fills: place the legs, or cancel the other leg."""
        if order.status is not OrderStatus.FILLED:
            return
        if order.parent_id is not None:
            for oid, other in list(self._orders.items()):
                if other.parent_id == order.parent_id and other.status is OrderStatus.OPEN:
                    self._orders[oid] = dataclasses.replace(other, status=OrderStatus.CANCELED)
            return
        i = order.intent
        legs = []
        if i.stop_loss is not None:
            legs.append(dict(order_type=OrderType.STOP, stop_price=i.stop_loss))
        if i.take_profit is not None:
            legs.append(dict(order_type=OrderType.LIMIT, limit_price=i.take_profit))
        for leg in legs:
            intent = OrderIntent(
                i.account_ref,
                i.instrument,
                Side.SELL,
                order.filled_quantity,
                time_in_force=TimeInForce.GTC,
                rationale=f"bracket leg of {order.order_id}",
                source="bracket",
                **leg,
            )
            child = Order(
                f"paper-{uuid.uuid4().hex[:12]}",
                intent,
                OrderStatus.OPEN,
                submitted_at=self._clock(),
                parent_id=order.order_id,
            )
            self._orders[child.order_id] = child

    def _work_resting_orders(self) -> None:
        changed = False
        for oid in list(self._orders):
            order = self._orders[oid]  # re-read: a filled leg cancels its sibling
            if order.status is OrderStatus.OPEN:
                updated = self._try_fill(order)
                if updated is not order:
                    self._orders[oid] = updated
                    self._after(updated)
                    changed = True
        if changed:
            self._save()

    def _mark(self, symbol: str) -> Decimal:
        try:
            q = self._data.quote(Instrument(symbol))
        except Exception:
            return self._positions[symbol][1]  # no quote: value at cost
        for price in (q.last, q.bid, q.ask):
            if _usable(price):
                return price
        return self._positions[symbol][1]

    # -- persistence -----------------------------------------------------------------
    def _save(self) -> None:
        if not self._path:
            return
        from ..connectors.tools import to_jsonable

        state = {
            "cash": str(self.cash),
            "positions": {s: [str(q), str(a)] for s, (q, a) in self._positions.items()},
            "orders": [
                {**to_jsonable(o), "broker_payload": o.broker_payload}
                for o in self._orders.values()
            ],
            "fills": [to_jsonable(f) for f in self.fills],
        }
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=2, default=str))
        tmp.replace(self._path)

    def _load(self, path: Path) -> None:
        state = json.loads(path.read_text())
        self.cash = Decimal(state["cash"])
        self._positions = {s: (Decimal(q), Decimal(a)) for s, (q, a) in state["positions"].items()}
        orders = [_order_from_json(o) for o in state.get("orders", [])]
        self._orders = {o.order_id: o for o in orders}
        self.fills = [_fill_from_json(f) for f in state.get("fills", [])]


def _group(order: Order) -> str:
    return order.parent_id or order.order_id


def _usable(price: Decimal | None) -> bool:
    return price is not None and price.is_finite() and price > 0


def _touch(quote: Quote, side: Side) -> Decimal | None:
    """The price a market order would trade at: ask for buys, bid for sells, else last."""
    first = quote.ask if side is Side.BUY else quote.bid
    for price in (first, quote.last):
        if _usable(price):
            return price
    return None


def _dec(value: Any) -> Decimal | None:
    return None if value is None else Decimal(str(value))


def _when(value: str | None) -> datetime | None:
    return None if value is None else datetime.fromisoformat(value)


def _instrument_from_json(d: dict[str, Any]) -> Instrument:
    opt = d.get("option")
    option = None
    if opt:
        option = OptionDetails(
            opt["underlying"],
            datetime.fromisoformat(opt["expiry"]),
            Decimal(opt["strike"]),
            OptionRight(opt["right"]),
            int(opt.get("multiplier", 100)),
        )
    return Instrument(
        d["symbol"],
        AssetClass(d.get("asset_class", "equity")),
        d.get("exchange"),
        d.get("currency", "USD"),
        option,
    )


def _order_from_json(d: dict[str, Any]) -> Order:
    i = d["intent"]
    intent = OrderIntent(
        i["account_ref"],
        _instrument_from_json(i["instrument"]),
        Side(i["side"]),
        Decimal(i["quantity"]),
        OrderType(i["order_type"]),
        limit_price=_dec(i.get("limit_price")),
        stop_price=_dec(i.get("stop_price")),
        time_in_force=TimeInForce(i.get("time_in_force", "day")),
        rationale=i.get("rationale", ""),
        source=i.get("source", "agent"),
        stop_loss=_dec(i.get("stop_loss")),
        take_profit=_dec(i.get("take_profit")),
    )
    return Order(
        d["order_id"],
        intent,
        OrderStatus(d["status"]),
        Decimal(d.get("filled_quantity", "0")),
        _dec(d.get("avg_fill_price")),
        _when(d.get("submitted_at")),
        d.get("broker_payload") or {},
        d.get("parent_id"),
    )


def _fill_from_json(d: dict[str, Any]) -> Fill:
    return Fill(
        d["order_id"],
        _instrument_from_json(d["instrument"]),
        Side(d["side"]),
        Decimal(d["quantity"]),
        Decimal(d["price"]),
        datetime.fromisoformat(d["ts"]),
        Decimal(d.get("fee", "0")),
    )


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
