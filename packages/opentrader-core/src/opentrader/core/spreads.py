"""Option spreads: several contracts on one ticket, traded at one net price.

A spread is an `OrderIntent` with `legs` (see `models.OrderIntent`). Two shapes are taken,
each with every leg's ratio 1, on one underlying and one expiry:

- A vertical: a call bought and a call sold (or two puts) at different strikes. It is a
  debit spread when the bought leg is the dearer one (the lower call, the higher put) and a
  credit spread otherwise. A debit spread can lose the debit; a credit spread the width
  between the strikes less the credit.
- An iron condor: a put credit spread below a call credit spread. It can lose the wider
  wing's width less the credit, since the price can end past one wing only. Its legs the
  other way round (what closes one) are a reverse iron condor, a debit.

A spread is closed by the same contracts the other way round, which is itself one of these
shapes (a debit vertical closes as a credit, and so on).

Every short leg is covered by a long leg of the same order, so no spread is naked. Prices
are per share like every option price; max loss and gain are dollars for the whole order.
`pair_shorts` reads coverage the same way off positions held, once a spread has filled and
its legs are positions of their own.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from .models import (
    Instrument,
    OptionDetails,
    OptionLeg,
    OptionRight,
    Order,
    OrderIntent,
    Quote,
    Side,
)
from .options import describe_contract, resolve_instrument

ZERO = Decimal(0)


@dataclass(frozen=True)
class SpreadShape:
    """What a spread is and what it can make or lose, for the whole order."""

    kind: str  # call debit spread, put credit spread, iron condor, ...
    underlying: str
    expiry: date
    width: Decimal  # per share: between the strikes, or the wider wing of a condor
    debit: bool
    max_loss: Decimal
    max_gain: Decimal
    multiplier: int
    strikes: tuple[Decimal, ...]  # low to high


def analyze(intent: OrderIntent) -> SpreadShape:
    """The shape of a spread intent, with its max loss and gain at its net limit. Raises
    ValueError for legs that aren't a vertical or an iron condor, or a side or net price
    that doesn't fit them."""
    shape = shape_of(intent.legs)
    if (intent.side is Side.BUY) != shape.debit:
        want = "buy (a net debit)" if shape.debit else "sell (a net credit)"
        raise ValueError(f"a {shape.kind} is a {want}, not a {intent.side.value}")
    net = intent.limit_price
    if net is None or net <= 0:
        raise ValueError("a spread needs a positive net limit price")
    if net >= shape.width:
        what = "debit" if shape.debit else "credit"
        raise ValueError(
            f"a net {what} of {net} is not under the {shape.width.normalize():f} between the "
            "strikes, so the spread can't make money"
        )
    scale = shape.multiplier * intent.quantity
    if shape.debit:
        loss, gain = net * scale, (shape.width - net) * scale
    else:
        loss, gain = (shape.width - net) * scale, net * scale
    return SpreadShape(
        shape.kind,
        shape.underlying,
        shape.expiry,
        shape.width,
        shape.debit,
        loss,
        gain,
        shape.multiplier,
        shape.strikes,
    )


def shape_of(legs: Sequence[OptionLeg]) -> SpreadShape:
    """The shape of `legs`, with no price yet (max loss and gain are zero). Raises
    ValueError for anything but a vertical or an iron condor."""
    if len(legs) not in (2, 4):
        raise ValueError("a spread is two legs (a vertical) or four (an iron condor)")
    options = []
    for leg in legs:
        if leg.instrument.option is None:
            raise ValueError(f"{leg.instrument.symbol} is not an option contract")
        if leg.ratio != 1:
            raise ValueError("every leg of a spread trades one contract per spread (ratio 1)")
        options.append(leg.instrument.option)
    if len({o.underlying for o in options}) != 1:
        raise ValueError("every leg of a spread is on the same underlying")
    if len({o.expiry.date() for o in options}) != 1:
        raise ValueError("every leg of a spread expires on the same day")
    if len({o.multiplier for o in options}) != 1:
        raise ValueError("every leg of a spread has the same contract size")
    if len({leg.instrument.symbol for leg in legs}) != len(legs):
        raise ValueError("a spread's legs are different contracts")
    first = options[0]
    strikes = tuple(sorted(o.strike for o in options))
    if len(legs) == 2:
        bought = [leg for leg in legs if leg.side is Side.BUY]
        if len(bought) != 1:
            raise ValueError("a vertical spread buys one contract and sells the other")
        if options[0].right is not options[1].right:
            raise ValueError("a vertical spread is two calls or two puts")
        if options[0].strike == options[1].strike:
            raise ValueError("a vertical spread's legs have different strikes")
        long_strike = _option(bought[0].instrument).strike
        short_strike = next(o.strike for o in options if o.strike != long_strike)
        right = first.right
        debit = (
            long_strike < short_strike if right is OptionRight.CALL else long_strike > short_strike
        )
        kind = f"{right.value} {'debit' if debit else 'credit'} spread"
        width = abs(long_strike - short_strike)
        return SpreadShape(
            kind,
            first.underlying,
            first.expiry.date(),
            width,
            debit,
            ZERO,
            ZERO,
            first.multiplier,
            strikes,
        )
    wings = {}
    for right in OptionRight:
        mine = [leg for leg in legs if _option(leg.instrument).right is right]
        sides = {leg.side for leg in mine}
        if len(mine) != 2 or sides != {Side.BUY, Side.SELL}:
            raise ValueError(
                "an iron condor buys one put and sells one put, and buys one call and sells "
                "one call"
            )
        strike = {leg.side: _option(leg.instrument).strike for leg in mine}
        wings[right] = (strike[Side.BUY], strike[Side.SELL])
    put_long, put_short = wings[OptionRight.PUT]
    call_long, call_short = wings[OptionRight.CALL]
    if put_long < put_short <= call_short < call_long:
        kind, debit = "iron condor", False
    elif put_short < put_long <= call_long < call_short:  # the condor the other way: its close
        kind, debit = "reverse iron condor", True
    else:
        raise ValueError(
            "an iron condor sells a put and a call and buys a put further below and a call "
            "further above: long put < short put <= short call < long call (or, to close one, "
            "each leg the other way round)"
        )
    width = max(abs(put_short - put_long), abs(call_long - call_short))
    return SpreadShape(
        kind,
        first.underlying,
        first.expiry.date(),
        width,
        debit,
        ZERO,
        ZERO,
        first.multiplier,
        strikes,
    )


def legs_from(buy: Sequence[str], sell: Sequence[str]) -> tuple[OptionLeg, ...]:
    """Legs from OCC symbols bought and sold, bought first. Raises ValueError for a symbol
    that isn't an option contract."""
    legs = []
    for symbols, side in ((buy, Side.BUY), (sell, Side.SELL)):
        for symbol in symbols:
            inst = resolve_instrument(symbol)
            if inst.option is None:
                raise ValueError(f"{symbol!r} is not an option symbol like AAPL250117C00190000")
            legs.append(OptionLeg(inst, side))
    return tuple(legs)


def side_of(legs: Sequence[OptionLeg]) -> Side:
    """Buy for a debit spread, sell for a credit spread (an iron condor is a credit)."""
    return Side.BUY if shape_of(legs).debit else Side.SELL


def closing(intent: OrderIntent) -> tuple[OptionLeg, ...]:
    """The legs of the spread that closes `intent`'s: each leg the other way round."""
    flip = {Side.BUY: Side.SELL, Side.SELL: Side.BUY}
    return tuple(OptionLeg(leg.instrument, flip[leg.side], leg.ratio) for leg in intent.legs)


def _option(inst: Instrument) -> OptionDetails:
    if inst.option is None:
        raise ValueError(f"{inst.symbol} is not an option contract")
    return inst.option


# -- prices ----------------------------------------------------------------------------------
def _usable(price: Decimal | None) -> bool:
    return price is not None and price.is_finite() and price > 0


def leg_mid(quote: Quote | None) -> Decimal | None:
    if quote is None or quote.bid is None or quote.ask is None:
        return None
    if not (_usable(quote.bid) and _usable(quote.ask)) or quote.ask < quote.bid:
        return None
    return (quote.bid + quote.ask) / 2


def leg_touch(quote: Quote | None, side: Side) -> Decimal | None:
    """What a leg trades at right away: the ask to buy it, the bid to sell it."""
    if quote is None:
        return None
    price = quote.ask if side is Side.BUY else quote.bid
    return price if _usable(price) else None


def _net(intent: OrderIntent, prices: Sequence[Decimal | None]) -> Decimal | None:
    """Net price of the legs at `prices` (one each, per share), in the intent's terms: the
    debit paid for a buy, the credit taken in for a sell. None when a leg has no price."""
    if len(prices) != len(intent.legs):
        return None
    paid = ZERO
    for leg, price in zip(intent.legs, prices, strict=True):
        if price is None:
            return None
        paid += price * leg.ratio if leg.side is Side.BUY else -price * leg.ratio
    return paid if intent.side is Side.BUY else -paid


def net_mid(intent: OrderIntent, quotes: Sequence[Quote | None]) -> Decimal | None:
    """The spread's fair net price: from each leg's bid/ask midpoint."""
    return _net(intent, [leg_mid(q) for q in quotes])


def net_natural(intent: OrderIntent, quotes: Sequence[Quote | None]) -> Decimal | None:
    """The net price trading every leg at once would get: buys at the ask, sells at the bid
    (the worst of the quotes for this order)."""
    if len(quotes) != len(intent.legs):
        return None
    prices = [leg_touch(q, leg.side) for leg, q in zip(intent.legs, quotes, strict=True)]
    return _net(intent, prices)


# -- words -----------------------------------------------------------------------------------
def describe_intent(intent: OrderIntent) -> str:
    """AAPL Nov 20 '26 190/200 call debit spread, or the contract or symbol of a one-leg
    order (see `describe_contract`)."""
    if not intent.legs:
        return describe_contract(intent.instrument)
    try:
        shape = shape_of(intent.legs)
    except ValueError:
        return "spread: " + describe_legs(intent)
    strikes = "/".join(f"{k.normalize():f}" for k in shape.strikes)
    return f"{shape.underlying} {shape.expiry:%b %d '%y} {strikes} {shape.kind}"


def describe_legs(intent: OrderIntent) -> str:
    """buy 1 AAPL Nov 20 '26 190 call, sell 1 AAPL Nov 20 '26 200 call"""
    return ", ".join(
        f"{side.value} {qty.normalize():f} {describe_contract(inst)}"
        for inst, side, qty in intent.leg_orders()
    )


def price_words(intent: OrderIntent) -> str:
    """How a spread is priced: net debit 2.50, or net credit 1.20."""
    what = "debit" if intent.side is Side.BUY else "credit"
    return f"net {what} {intent.limit_price}"


def risk_words(intent: OrderIntent) -> str:
    """max loss $250.00, max gain $750.00: what a spread can lose and make at expiry ("" for
    an order that isn't a spread one can trade)."""
    if not intent.legs:
        return ""
    try:
        shape = analyze(intent)
    except ValueError:
        return ""
    return f"max loss ${shape.max_loss:,.2f}, max gain ${shape.max_gain:,.2f}"


def limit_words(intent: OrderIntent) -> str:
    """limit 2.50, or for a spread its net debit or credit."""
    return price_words(intent) if intent.legs else f"limit {intent.limit_price}"


# -- coverage of positions held --------------------------------------------------------------
@dataclass(frozen=True)
class Pair:
    """Short contracts covered by long ones held: same underlying and right, the long
    expiring no sooner. `collateral` is what the pair can still lose in dollars (the strikes'
    distance when the long is further out of the money), zero when the long fully covers."""

    short: Instrument
    long: Instrument
    quantity: Decimal
    collateral: Decimal


def pair_shorts(
    holdings: Mapping[str, Decimal],
) -> tuple[list[Pair], dict[str, Decimal]]:
    """Short option positions in `holdings` (symbol -> signed contracts) paired with long
    ones that cover them, and what is left unpaired: short contracts that need shares (a
    call) or cash (a put) behind them. Greedy, so it can leave more unpaired than the best
    pairing would; it never pairs what doesn't cover."""
    longs: dict[str, Decimal] = {}
    shorts: list[tuple[Instrument, Decimal]] = []
    for symbol, qty in holdings.items():
        if not qty:
            continue
        inst = resolve_instrument(symbol)
        if inst.option is None:
            continue
        if qty > 0:
            longs[inst.symbol] = qty
        else:
            shorts.append((inst, -qty))
    shorts.sort(key=lambda s: (_option(s[0]).expiry, _option(s[0]).strike))
    pairs: list[Pair] = []
    unpaired: dict[str, Decimal] = {}
    for short, need in shorts:
        so = _option(short)
        while need > 0:
            best: tuple[Decimal, datetime, str] | None = None
            for symbol, left in longs.items():
                lo = resolve_instrument(symbol).option
                if (
                    left <= 0
                    or lo is None
                    or lo.underlying != so.underlying
                    or lo.right is not so.right
                    or lo.multiplier != so.multiplier
                    or lo.expiry.date() < so.expiry.date()
                ):
                    continue
                if so.right is OptionRight.CALL:
                    gap = max(lo.strike - so.strike, ZERO)
                else:
                    gap = max(so.strike - lo.strike, ZERO)
                key = (gap, lo.expiry, symbol)
                if best is None or key < best:
                    best = key
            if best is None:
                unpaired[short.symbol] = unpaired.get(short.symbol, ZERO) + need
                break
            gap, _, symbol = best
            used = min(need, longs[symbol])
            longs[symbol] -= used
            need -= used
            pairs.append(Pair(short, resolve_instrument(symbol), used, gap * so.multiplier * used))
    return pairs, unpaired


def collateral(pairs: Sequence[Pair]) -> Decimal:
    """What `pairs` can lose together at expiry, in dollars: at most the sum of their
    `collateral`, less where they can't all lose at once. A put pair loses only below its
    short strike and a call pair only above its own, so an iron condor held can lose its wider
    wing, not both. Pairs are taken together by underlying and the short's expiry, each
    priced at the stock's price then (a long expiring later is worth its intrinsic value at
    least); their losses change slope only at strikes, so the worst is at one of those."""
    groups: dict[tuple[str, date], list[Pair]] = {}
    for p in pairs:
        so = _option(p.short)
        groups.setdefault((so.underlying, so.expiry.date()), []).append(p)
    total = ZERO
    for group in groups.values():
        prices = {ZERO}
        for p in group:
            prices |= {_option(p.short).strike, _option(p.long).strike}
        total += max(sum((_pair_loss(p, s) for p in group), ZERO) for s in prices)
    return total


def _pair_loss(p: Pair, price: Decimal) -> Decimal:
    """What a pair loses with the stock at `price` at the short's expiry, in dollars."""
    so, lo = _option(p.short), _option(p.long)

    def worth(o: OptionDetails) -> Decimal:
        gap = price - o.strike if o.right is OptionRight.CALL else o.strike - price
        return max(gap, ZERO)

    return max(worth(so) - worth(lo), ZERO) * so.multiplier * p.quantity


def spread_fills(order: Order) -> list[dict[str, Any]]:
    """A filled spread's legs as the journal keeps them: each contract, its side, how many
    and at what price (None when the broker gave no price for a leg)."""
    prices: list[Decimal | None] = list(order.leg_prices)
    prices += [None] * (len(order.intent.legs) - len(prices))
    return [
        {
            "symbol": leg.instrument.symbol,
            "side": leg.side.value,
            "quantity": order.filled_quantity * leg.ratio,
            "price": price,
        }
        for leg, price in zip(order.intent.legs, prices, strict=False)
    ]
