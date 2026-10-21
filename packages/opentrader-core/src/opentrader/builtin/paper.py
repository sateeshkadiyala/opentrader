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
- Options (OCC symbols): market and limit orders at the contract's quote, times 100 shares a
  contract. Selling to open is allowed only covered: a call needs 100 free shares a contract
  (held back from sale while it is open), a put sets aside strike x 100 of cash. A contract
  past its expiry date settles in cash at its intrinsic value against the stock's price (an
  in-the-money call pays stock minus strike), as one closing order; real exercise and
  assignment deliver shares instead.
- Crypto (BTC/USD): market and limit orders around the clock, in fractions, with no
  brackets and no short selling.
- No fees or slippage.
State lives in memory, or in a JSON file when `state_path` is given. The file keeps cash,
positions, orders and fills, so resting orders survive a restart. Another process (or another
broker on the same file) may trade it too: when the file changed since this one last read or
wrote it, it is read again before the next call.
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
    OrderIntent,
    OrderStatus,
    OrderType,
    Position,
    Quote,
    Side,
    TimeInForce,
)
from ..core.options import multiplier, resolve_instrument
from ..core.ports import MarketDataPort, Port
from ..core.serialize import fill_from_json, order_from_json
from ..governance.calendar import MARKET_TZ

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
        self._stamp: tuple[int, int, int] | None = None  # the file as last read or written
        self._refresh()

    # -- BrokerPort ------------------------------------------------------------------
    def account(self) -> Account:
        self._refresh()
        self._work_resting_orders()
        equity = self.cash + sum((self._value(sym) for sym in self._positions), Decimal(0))
        return Account(self._ref, "USD", self.cash, equity, self.cash - self._reserved_cash())

    def positions(self) -> list[Position]:
        self._refresh()
        self._work_resting_orders()
        return [
            Position(self._ref, resolve_instrument(sym), qty, avg, self._value(sym))
            for sym, (qty, avg) in sorted(self._positions.items())
        ]

    def orders(self, status: OrderStatus | None = None) -> list[Order]:
        self._refresh()
        self._work_resting_orders()
        return [o for o in self._orders.values() if status is None or o.status is status]

    def submit(self, order: ApprovedOrder) -> Order:
        if not isinstance(order, ApprovedOrder):
            raise TypeError("PaperBroker.submit needs an ApprovedOrder from the governance layer")
        self._refresh()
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
        self._refresh()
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
        inst = intent.instrument
        if inst.asset_class not in (AssetClass.EQUITY, AssetClass.OPTION, AssetClass.CRYPTO):
            return f"the paper broker doesn't trade {inst.asset_class.value}"
        if inst.asset_class is AssetClass.CRYPTO:
            if intent.order_type not in (OrderType.MARKET, OrderType.LIMIT):
                return "crypto takes market and limit orders only"
            if intent.bracketed:
                return "crypto takes no stop-loss or take-profit"
        if intent.order_type is OrderType.STOP and intent.side is Side.BUY:
            return "buy stop orders are not simulated yet"
        if intent.order_type not in (OrderType.MARKET, OrderType.LIMIT, OrderType.STOP):
            return f"{intent.order_type.value} orders are not simulated yet"
        if inst.option is not None and intent.order_type is OrderType.STOP:
            return "stop orders on options are not simulated"
        if intent.side is Side.SELL or intent.order_type is OrderType.LIMIT:
            return self._shortfall(intent, intent.limit_price)
        return None

    def _shortfall(
        self, intent: Any, price: Decimal | None, exclude: Order | None = None
    ) -> str | None:
        """Why the account can't take this order at `price` (None: it can). Buys need cash,
        sells need free shares or contracts, and an option sold to open must be covered."""
        inst, qty = intent.instrument, intent.quantity
        symbol, mult = inst.symbol, multiplier(inst)
        held = self._held(symbol)
        exclude_id = exclude.order_id if exclude is not None else None
        if intent.side is Side.BUY:
            if held < 0 and qty > -held:
                return f"buy at most {-held} to close the short; this can't open a long as well"
            if price is None:
                return None
            cost = price * qty * mult
            available = self.cash - self._reserved_cash(exclude=exclude_id)
            if cost > available:
                return f"insufficient cash: need {cost}, have {available}"
            return None
        if held > 0:
            free = held - self._reserved_shares(symbol, exclude=exclude)
            if qty > free:
                unit = "contracts" if inst.option else "shares"
                return (
                    f"cannot sell {qty}; {free} {unit} are free after open sell orders, "
                    "protective stops and covered calls included (no short selling)"
                )
            return None
        if inst.option is None:
            return f"cannot sell {qty}; holding none (no short selling)"
        option = inst.option
        if option.right.value == "call":
            stock = option.underlying
            free = self._held(stock) - self._reserved_shares(stock, exclude=exclude)
            if qty * mult > free:
                return (
                    f"a covered call needs {qty * mult} free shares of {stock}; {free} are free "
                    "(naked calls are not allowed)"
                )
            return None
        need = option.strike * mult * qty
        available = self.cash - self._reserved_cash(exclude=exclude_id)
        if need > available:
            return f"a cash-secured put needs {need} of cash; {available} is free"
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
        """Cash open buy limits would spend, plus what cash-secured puts hold back."""
        buys = sum(
            (
                o.intent.limit_price * o.intent.quantity * multiplier(o.intent.instrument)
                for o in self._open(Side.BUY, exclude)
                if o.intent.limit_price is not None
            ),
            Decimal(0),
        )
        puts = Decimal(0)
        for sym, (qty, _) in self._positions.items():
            inst = resolve_instrument(sym)
            if qty < 0 and inst.option is not None and inst.option.right.value == "put":
                puts += inst.option.strike * multiplier(inst) * -qty
        for o in self._open(Side.SELL, exclude):
            option = o.intent.instrument.option
            if (
                option is not None
                and option.right.value == "put"
                and self._held(o.intent.instrument.symbol) <= 0
            ):
                puts += option.strike * multiplier(o.intent.instrument) * o.intent.quantity
        return buys + puts

    def _reserved_shares(self, symbol: str, exclude: Order | None = None) -> Decimal:
        """Shares held back by open sells, and by calls written against them. The two legs
        of a bracket can't both fill, so they count once; `exclude` leaves out an order and
        its other leg."""
        groups: dict[str, Decimal] = {}
        covering = Decimal(0)
        for o in self._open(Side.SELL):
            key = _group(o)
            if exclude is not None and key == _group(exclude):
                continue
            option = o.intent.instrument.option
            if o.intent.instrument.symbol == symbol:
                groups[key] = max(groups.get(key, Decimal(0)), o.intent.quantity)
            elif (
                option is not None
                and option.underlying == symbol
                and option.right.value == "call"
                and self._held(o.intent.instrument.symbol) <= 0
            ):
                covering += o.intent.quantity * multiplier(o.intent.instrument)
        for sym, (qty, _) in self._positions.items():
            inst = resolve_instrument(sym)
            option = inst.option
            if qty < 0 and option is not None and option.underlying == symbol:
                if option.right.value == "call":
                    covering += -qty * multiplier(inst)
        return sum(groups.values(), Decimal(0)) + covering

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
        reason = self._shortfall(intent, price, exclude=order)
        if reason:
            return dataclasses.replace(
                order, status=OrderStatus.REJECTED, broker_payload={"reason": reason}
            )
        self._apply_fill(intent.instrument, intent.side, intent.quantity, price)
        fill = Fill(
            order.order_id, intent.instrument, intent.side, intent.quantity, price, self._clock()
        )
        self.fills.append(fill)
        return dataclasses.replace(
            order, status=OrderStatus.FILLED, filled_quantity=intent.quantity, avg_fill_price=price
        )

    def _apply_fill(self, inst: Instrument, side: Side, qty: Decimal, price: Decimal) -> None:
        """Move cash and the position. A short (a written option) is a negative quantity
        whose average price is the premium taken in; orders never flip a position."""
        symbol = inst.symbol
        held, avg = self._positions.get(symbol, (Decimal(0), Decimal(0)))
        change = qty if side is Side.BUY else -qty
        self.cash -= change * price * multiplier(inst)
        new_qty = held + change
        if not new_qty:
            del self._positions[symbol]
        elif held == 0 or (held > 0) == (change > 0):  # opening or adding
            self._positions[symbol] = (new_qty, (abs(held) * avg + qty * price) / abs(new_qty))
        else:
            self._positions[symbol] = (new_qty, avg)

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
        changed = self._settle_expired()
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
        inst = resolve_instrument(symbol)
        try:
            q = self._data.quote(inst)
        except Exception:
            return self._positions[symbol][1]  # no quote: value at cost
        prices: tuple[Decimal | None, ...] = (q.last, q.bid, q.ask)
        if inst.option is not None:  # an option's last trade can be hours old: use the mid
            mid = (q.bid + q.ask) / 2 if _usable(q.bid) and _usable(q.ask) else None
            prices = (mid, q.last, q.bid, q.ask)
        for price in prices:
            if _usable(price):
                return price
        return self._positions[symbol][1]

    def _value(self, symbol: str) -> Decimal:
        qty = self._positions[symbol][0]
        return self._mark(symbol) * qty * multiplier(resolve_instrument(symbol))

    def _settle_expired(self) -> bool:
        """Close contracts past their expiry at intrinsic value, as one filled order each,
        linked to the last order on the contract so the journal can follow it."""
        today = self._clock().astimezone(MARKET_TZ).date()
        changed = False
        for symbol in list(self._positions):
            inst = resolve_instrument(symbol)
            option = inst.option
            if option is None or option.expiry.date() >= today:
                continue
            for oid, o in list(self._orders.items()):
                if o.status is OrderStatus.OPEN and o.intent.instrument.symbol == symbol:
                    self._orders[oid] = dataclasses.replace(o, status=OrderStatus.EXPIRED)
            try:
                q = self._data.quote(Instrument(option.underlying))
                spot = next(p for p in (q.last, q.bid, q.ask) if _usable(p))
            except Exception:
                continue  # no stock price: try again on the next read
            if option.right.value == "call":
                intrinsic = max(spot - option.strike, Decimal(0))
            else:
                intrinsic = max(option.strike - spot, Decimal(0))
            qty = self._positions[symbol][0]
            side = Side.SELL if qty > 0 else Side.BUY
            last = max(
                (
                    o
                    for o in self._orders.values()
                    if o.intent.instrument.symbol == symbol and o.status is OrderStatus.FILLED
                ),
                key=lambda o: o.submitted_at or datetime.min.replace(tzinfo=UTC),
                default=None,
            )
            intent = OrderIntent(
                self._ref,
                inst,
                side,
                abs(qty),
                OrderType.LIMIT,
                limit_price=intrinsic.quantize(Decimal("0.01")) if intrinsic else Decimal("0.01"),
                rationale=f"expired {option.expiry.date()}, settled at intrinsic {intrinsic}",
                source="expiry",
            )
            order = Order(
                f"paper-{uuid.uuid4().hex[:12]}",
                intent,
                OrderStatus.FILLED,
                abs(qty),
                intrinsic,
                self._clock(),
                parent_id=last.order_id if last is not None else None,
            )
            self._apply_fill(inst, side, abs(qty), intrinsic)
            self._orders[order.order_id] = order
            self.fills.append(Fill(order.order_id, inst, side, abs(qty), intrinsic, self._clock()))
            changed = True
        return changed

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
        self._stamp = _stamp(self._path)

    def _refresh(self) -> None:
        if not self._path:
            return
        stamp = _stamp(self._path)
        if stamp is not None and stamp != self._stamp:
            self._load(self._path)
            self._stamp = stamp

    def _load(self, path: Path) -> None:
        state = json.loads(path.read_text())
        self.cash = Decimal(state["cash"])
        self._positions = {s: (Decimal(q), Decimal(a)) for s, (q, a) in state["positions"].items()}
        orders = [order_from_json(o) for o in state.get("orders", [])]
        self._orders = {o.order_id: o for o in orders}
        self.fills = [fill_from_json(f) for f in state.get("fills", [])]


def _stamp(path: Path) -> tuple[int, int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return st.st_ino, st.st_mtime_ns, st.st_size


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


class PaperConnector:
    descriptor = ConnectorDescriptor(
        id="paper",
        title="Paper broker (simulated)",
        ports=frozenset({Port.BROKER}),
        asset_classes=frozenset({AssetClass.EQUITY, AssetClass.OPTION, AssetClass.CRYPTO}),
        modes=frozenset({"paper"}),
        auth_fields=(
            AuthField(
                "starting_cash", "Starting cash (USD)", required=False, help="Default 100000"
            ),
            AuthField("state_path", "File to keep the paper account in", required=False),
        ),
        description="Simulated fills against live quotes. No money moves.",
    )

    def validate(
        self, credentials: Mapping[str, str], mode: Mode, **context: Any
    ) -> ValidationResult:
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
