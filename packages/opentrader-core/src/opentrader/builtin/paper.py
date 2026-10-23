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
- Spreads (verticals and iron condors, see `core.spreads`): one limit order at a net
  price, filled whole or not at all once the legs' quotes reach it (legs bought at the ask,
  sold at the bid), at the net limit. Each leg becomes a position of its own. A short leg a
  long one covers needs neither shares nor its strike in cash: only what the pair can still
  lose (the strikes' distance) is set aside, and the long leg can't be sold while that
  would leave the short one bare.
- Crypto (BTC/USD): market and limit orders around the clock, in fractions, with no
  brackets and no short selling.
- No fees or slippage.
State lives in memory, or in a JSON file when `state_path` is given. The file keeps cash,
positions, orders and fills, so resting orders survive a restart. Another process (or another
broker on the same file) may trade it too: each call that can change the account reads the
file again and writes it back while holding a lock on `<file>.lock` (fcntl; on Windows there
is no lock, so two programs trading one file at the same moment may lose an update). Quotes
are fetched before the lock is taken, so a slow quote doesn't hold up the other process.
"""

from __future__ import annotations

import dataclasses
import json
import os
import threading
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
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
from ..core.spreads import analyze, leg_touch, net_natural, pair_shorts
from ..governance.calendar import MARKET_TZ

try:
    import fcntl
except ImportError:  # Windows: no file lock (see the module docstring)
    fcntl = None  # type: ignore[assignment]

DEFAULT_STARTING_CASH = Decimal("100000")


class PaperBroker:
    mode: Literal["paper", "live"] = "paper"
    supports_spreads = True  # multi-leg option orders (see core.spreads)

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
        self._mutex = threading.Lock()  # threads of this process; the file lock covers others
        self._quotes: dict[str, Quote | None] | None = None  # fetched for the locked section
        self._refresh()

    # -- BrokerPort ------------------------------------------------------------------
    def account(self) -> Account:
        with self._locked(work=True):
            cash, held, reserved = self.cash, dict(self._positions), self._reserved_cash()
        equity = cash + sum((self._value(s, q, a) for s, (q, a) in held.items()), Decimal(0))
        return Account(self._ref, "USD", cash, equity, cash - reserved)

    def positions(self) -> list[Position]:
        with self._locked(work=True):
            held = sorted(self._positions.items())
        return [
            Position(self._ref, resolve_instrument(sym), qty, avg, self._value(sym, qty, avg))
            for sym, (qty, avg) in held
        ]

    def orders(self, status: OrderStatus | None = None) -> list[Order]:
        with self._locked(work=True):
            return [o for o in self._orders.values() if status is None or o.status is status]

    def submit(self, order: ApprovedOrder) -> Order:
        if not isinstance(order, ApprovedOrder):
            raise TypeError("PaperBroker.submit needs an ApprovedOrder from the governance layer")
        with self._locked(inst for inst, _, _ in order.intent.leg_orders()):
            return self._submit(order)

    def _submit(self, order: ApprovedOrder) -> Order:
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
        with self._locked():
            if order_id not in self._orders:
                raise KeyError(f"no paper order {order_id!r}")
            order = self._orders[order_id]
            if order.status is OrderStatus.OPEN:
                order = dataclasses.replace(order, status=OrderStatus.CANCELED)
                self._orders[order_id] = order
                self._save()
            return order

    @contextmanager
    def _locked(self, instruments: Iterable[Instrument] = (), work: bool = False) -> Iterator[None]:
        """Read the state afresh and hold the file for one call, so another process trading
        the same file can't lose this call's update or have its own lost. With `work`, resting
        orders are worked (and expired contracts settled) inside it. Quotes for those, and for
        `instruments`, are fetched first, outside the lock."""
        wanted = {i.symbol: i for i in instruments}
        if work:
            with self._mutex:  # a quick read of what to price; no network under it
                self._refresh()
                wanted.update(self._quote_needs())
        quotes: dict[str, Quote | None] = {}
        for symbol, inst in wanted.items():
            try:
                quotes[symbol] = self._data.quote(inst)
            except Exception:
                quotes[symbol] = None  # no price right now; read as such under the lock
        with self._mutex, _file_lock(self._path):
            self._refresh(force=True)
            self._quotes = quotes
            try:
                if work:
                    self._work_resting_orders()
                yield
            finally:
                self._quotes = None

    def _quote_needs(self) -> dict[str, Instrument]:
        """What working the resting orders will price: their contracts, and the stock under
        each expired contract held."""
        needs = {
            inst.symbol: inst
            for o in self._orders.values()
            if o.status is OrderStatus.OPEN
            for inst, _, _ in o.intent.leg_orders()
        }
        today = self._clock().astimezone(MARKET_TZ).date()
        for symbol in self._positions:
            option = resolve_instrument(symbol).option
            if option is not None and option.expiry.date() < today:
                needs[option.underlying] = Instrument(option.underlying)
        return needs

    def _quote(self, inst: Instrument) -> Quote:
        """A quote fetched before the lock was taken, else (an order another process added
        meanwhile) a fresh one."""
        if self._quotes is not None and inst.symbol in self._quotes:
            quote = self._quotes[inst.symbol]
            if quote is None:
                raise LookupError(f"no quote for {inst.symbol}")
            return quote
        return self._data.quote(inst)

    # -- simulation ------------------------------------------------------------------
    def _reject_reason(self, intent: Any) -> str | None:
        inst = intent.instrument
        if intent.legs:
            return self._spread_reason(intent)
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
            if inst.option is not None:  # a long contract may be what covers a short one
                return self._fits_after([(inst, Side.SELL, qty, price or Decimal(0))], exclude)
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
                if o.intent.limit_price is not None  # a debit spread's too: its debit
            ),
            Decimal(0),
        )
        pairs, unpaired = pair_shorts({s: q for s, (q, _) in self._positions.items()})
        puts = sum((p.collateral for p in pairs), Decimal(0))  # what covered shorts can lose
        for sym, qty in unpaired.items():
            inst = resolve_instrument(sym)
            if inst.option is not None and inst.option.right.value == "put":
                puts += inst.option.strike * multiplier(inst) * qty
        for o in self._open(Side.SELL, exclude):
            option = o.intent.instrument.option
            if o.intent.legs:  # a credit spread: what it can lose, unless it closes
                if self._spread_opens(o.intent):
                    try:
                        puts += analyze(o.intent).max_loss
                    except ValueError:
                        pass
            elif (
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
        for o in self._orders.values():
            if o.status is not OrderStatus.OPEN or not o.intent.legs:
                continue
            if exclude is not None and o.order_id == exclude.order_id:
                continue
            for inst, side, qty in o.intent.leg_orders():  # a resting spread's sold legs
                if side is Side.SELL and inst.symbol == symbol:
                    groups[o.order_id] = groups.get(o.order_id, Decimal(0)) + qty
        for o in self._open(Side.SELL):
            key = _group(o)
            if (exclude is not None and key == _group(exclude)) or o.intent.legs:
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
        # short calls held that no long call covers
        _, unpaired = pair_shorts({s: q for s, (q, _) in self._positions.items()})
        for sym, qty in unpaired.items():
            inst = resolve_instrument(sym)
            option = inst.option
            if option is not None and option.underlying == symbol:
                if option.right.value == "call":
                    covering += qty * multiplier(inst)
        return sum(groups.values(), Decimal(0)) + covering

    # -- spreads ---------------------------------------------------------------------
    def _spread_opens(self, intent: OrderIntent) -> bool:
        """Whether a spread opens its legs (any leg not against a position held)."""
        for inst, side, _ in intent.leg_orders():
            held = self._held(inst.symbol)
            if held == 0 or (held > 0) == (side is Side.BUY):
                return True
        return False

    def _spread_reason(self, intent: OrderIntent, exclude: Order | None = None) -> str | None:
        """Why the account can't take this spread (None: it can): a shape that isn't a
        vertical or an iron condor, legs that would open some positions and close others,
        or more to close than is free."""
        try:
            shape = analyze(intent)
        except ValueError as exc:
            return str(exc)
        legs = intent.leg_orders()
        closes = [
            self._held(inst.symbol) != 0 and (self._held(inst.symbol) > 0) != (side is Side.BUY)
            for inst, side, _ in legs
        ]
        if any(closes) and not all(closes):
            return "a spread opens every leg or closes every leg, not some of each"
        if all(closes):
            for inst, side, qty in legs:
                held = abs(self._held(inst.symbol))
                busy = (
                    self._reserved_shares(inst.symbol, exclude=exclude) if side is Side.SELL else 0
                )
                if qty > held - busy:
                    return (
                        f"cannot {side.value} {qty} of {inst.symbol} to close; {held - busy} free"
                    )
        # what it needs in cash: a debit, or what an opening credit spread can lose
        if intent.side is Side.BUY:
            need = intent.limit_price * intent.quantity * shape.multiplier
        else:
            need = Decimal(0) if all(closes) else shape.max_loss
        exclude_id = exclude.order_id if exclude is not None else None
        available = self.cash - self._reserved_cash(exclude=exclude_id)
        if need > available:
            return f"insufficient cash: need {need}, have {available}"
        return None

    def _try_fill_spread(self, order: Order) -> Order:
        """Fill every leg at once when the legs' quotes reach the net limit, or none."""
        intent = order.intent
        quotes = []
        for leg in intent.legs:
            try:
                quotes.append(self._quote(leg.instrument))
            except Exception:
                return order  # a leg has no price right now; the order keeps resting
        prices = [leg_touch(q, leg.side) for leg, q in zip(intent.legs, quotes, strict=True)]
        natural = net_natural(intent, quotes)
        limit = intent.limit_price
        if natural is None or limit is None or any(p is None for p in prices):
            return order
        if (natural > limit) if intent.side is Side.BUY else (natural < limit):
            return order  # not reachable at the quotes yet
        # Filled at the net limit, as one-leg limits are: the room left goes to the first
        # bought leg (paying a little more for it), so the legs add up to the limit exactly.
        slack = (limit - natural) if intent.side is Side.BUY else (natural - limit)
        leg_prices = [p for p in prices if p is not None]
        first_buy = next(n for n, leg in enumerate(intent.legs) if leg.side is Side.BUY)
        leg_prices[first_buy] += slack
        fills = [
            (inst, side, qty, price)
            for (inst, side, qty), price in zip(intent.leg_orders(), leg_prices, strict=True)
        ]
        reason = self._spread_reason(intent, exclude=order) or self._fits_after(fills, order)
        if reason:
            return dataclasses.replace(
                order, status=OrderStatus.REJECTED, broker_payload={"reason": reason}
            )
        for inst, side, qty, price in fills:
            self._apply_fill(inst, side, qty, price)
            self.fills.append(Fill(order.order_id, inst, side, qty, price, self._clock()))
        return dataclasses.replace(
            order,
            status=OrderStatus.FILLED,
            filled_quantity=intent.quantity,
            avg_fill_price=limit,
            leg_prices=tuple(leg_prices),
        )

    def _fits_after(
        self, fills: list[tuple[Instrument, Side, Decimal, Decimal]], exclude: Order | None
    ) -> str | None:
        """Why the account couldn't carry these fills (None: it could): after them, the cash
        set aside (debits, put strikes, what covered spreads can lose) must still be held,
        and so must the shares behind every short call no long call covers."""
        cash, positions = self.cash, dict(self._positions)
        exclude_id = exclude.order_id if exclude is not None else None
        try:
            for inst, side, qty, price in fills:
                self._apply_fill(inst, side, qty, price)
            short = self._reserved_cash(exclude=exclude_id) - self.cash
            if short > 0:
                return (
                    f"insufficient cash: {short} more is needed to cover what the options held "
                    "could lose"
                )
            for underlying in {i.option.underlying for i, _, _, _ in fills if i.option}:
                free = self._held(underlying) - self._reserved_shares(underlying, exclude=exclude)
                if free < 0:
                    return (
                        f"it would leave short {underlying} calls without the shares or long "
                        "calls that cover them (naked calls are not allowed)"
                    )
            return None
        finally:
            self.cash, self._positions = cash, positions

    def _try_fill(self, order: Order) -> Order:
        intent = order.intent
        if intent.legs:
            return self._try_fill_spread(order)
        try:
            quote = self._quote(intent.instrument)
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

    def _mark(self, symbol: str, avg: Decimal) -> Decimal:
        inst = resolve_instrument(symbol)
        try:
            q = self._data.quote(inst)
        except Exception:
            return avg  # no quote: value at cost
        prices: tuple[Decimal | None, ...] = (q.last, q.bid, q.ask)
        if inst.option is not None:  # an option's last trade can be hours old: use the mid
            mid = (q.bid + q.ask) / 2 if _usable(q.bid) and _usable(q.ask) else None
            prices = (mid, q.last, q.bid, q.ask)
        for price in prices:
            if _usable(price):
                return price
        return avg

    def _value(self, symbol: str, qty: Decimal, avg: Decimal) -> Decimal:
        return self._mark(symbol, avg) * qty * multiplier(resolve_instrument(symbol))

    def _settle_expired(self) -> bool:
        """Close contracts past their expiry at intrinsic value, as one filled order each,
        linked to the last order on the contract so the journal can follow it."""
        today = self._clock().astimezone(MARKET_TZ).date()
        changed = False
        for oid, o in list(self._orders.items()):  # held or not, a dead contract's orders end
            option = o.intent.instrument.option
            if o.status is OrderStatus.OPEN and option and option.expiry.date() < today:
                self._orders[oid] = dataclasses.replace(o, status=OrderStatus.EXPIRED)
                changed = True
        for symbol in list(self._positions):
            inst = resolve_instrument(symbol)
            option = inst.option
            if option is None or option.expiry.date() >= today:
                continue
            try:
                q = self._quote(Instrument(option.underlying))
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
                    if o.status is OrderStatus.FILLED
                    and any(i.symbol == symbol for i, _, _ in o.intent.leg_orders())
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
        # a name of this process's own, so two writers never share a half-written file
        tmp = self._path.with_name(f".{self._path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            tmp.write_text(json.dumps(state, indent=2, default=str))
            tmp.replace(self._path)
        finally:
            tmp.unlink(missing_ok=True)
        self._stamp = _stamp(self._path)

    def _refresh(self, force: bool = False) -> None:
        """Read the file if it changed since this broker last read or wrote it (always with
        `force`: under the lock, a write within the same clock tick must not be missed)."""
        if not self._path:
            return
        stamp = _stamp(self._path)
        if stamp is not None and (force or stamp != self._stamp):
            self._load(self._path)
            self._stamp = stamp

    def _load(self, path: Path) -> None:
        state = json.loads(path.read_text())
        self.cash = Decimal(state["cash"])
        self._positions = {s: (Decimal(q), Decimal(a)) for s, (q, a) in state["positions"].items()}
        orders = [order_from_json(o) for o in state.get("orders", [])]
        self._orders = {o.order_id: o for o in orders}
        self.fills = [fill_from_json(f) for f in state.get("fills", [])]


@contextmanager
def _file_lock(path: Path | None) -> Iterator[None]:
    """Hold `<path>.lock` exclusively (a sidecar, since the state file itself is replaced on
    every write). Without fcntl (Windows) or a file, nothing is locked."""
    if path is None or fcntl is None:
        yield
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_name(path.name + ".lock"), "a") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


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
