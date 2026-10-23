"""The web UI's own orders: the order ticket on a symbol's page, Add stop and Change stop or
target, and closing an option contract.

Nothing here reaches a broker except through the order gate, the path the agent's
`propose_order` takes. A form first gets a preview, `OrderGate.check`: every risk check, with
nothing journaled or sent, shown to the user as a ticket. Their Approve then goes through
`OrderGate.propose`, which runs every check again on fresh prices, with the click as the
approval ("web:local") as a `y` at the terminal is. The preview carries the reviewer's verdict
when it is on, and Approve uses that verdict again. Standing rules never approve these orders,
a live account needs the ticked Real money box, and an order whose price moved more than 2%
since the preview is refused, to be reviewed again.

A changed stop or target is cancel-and-replace: the old exit order is cancelled only after
the new one passed every check and was approved, right before it is sent. If the new one then
fails at the broker, the message says plainly that the position has lost its protection.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from decimal import ROUND_FLOOR, Decimal

from ..core.models import AssetClass, Instrument, Order, OrderIntent, OrderStatus, Side
from ..core.options import OptionQuote, OptionsDataPort
from ..core.ports import MarketDataPort
from ..core.spreads import describe_intent, limit_words
from ..governance.calendar import MARKET_TZ
from ..governance.gate import OrderGate, Ticket
from ..governance.reviewer import Review
from ..governance.risk import RiskLimits
from ..triggers.notify import MAX_DRIFT

CHAIN_EXPIRIES = 2
CHAIN_STRIKES = 5


@dataclass(frozen=True)
class Preview:
    """What an order would be right now: the ticket with its risk checks (`ticket.report`),
    the account's equity for the % at risk, and a note on how it was sized. `error` says why
    there is no ticket (no broker, a $ risk too small for one share)."""

    intent: OrderIntent | None = None
    ticket: Ticket | None = None
    equity: Decimal | None = None
    note: str = ""
    error: str | None = None

    @property
    def passed(self) -> bool:
        return self.ticket is not None and self.ticket.report.passed


@dataclass(frozen=True)
class ChainRow:
    strike: Decimal
    call: OptionQuote | None
    put: OptionQuote | None


@dataclass(frozen=True)
class OptionsView:
    """A small option chain for a symbol's page: the nearest expiries, a few strikes around
    the stock's price. `note` says why there is none (options off, a feed without chains)."""

    enabled: bool
    spot: Decimal | None = None
    expiries: tuple[tuple[date, tuple[ChainRow, ...]], ...] = ()
    note: str = ""


class UiTrader:
    """`gate()` opens a gate for the user's own clicks (no standing rules, approved by
    web:local); `data()` is the price feed, used under `data_lock`; `limits()` reads
    risk.toml."""

    def __init__(
        self,
        gate: Callable[[], OrderGate],
        *,
        data: Callable[[], MarketDataPort | None] = lambda: None,
        data_lock: threading.Lock | None = None,
        limits: Callable[[], RiskLimits] = RiskLimits,
    ) -> None:
        self._gate = gate
        self._data = data
        self._data_lock = data_lock or threading.Lock()
        self._limits = limits

    def allows(self, asset_class: AssetClass) -> bool:
        try:
            return asset_class in self._limits().asset_classes
        except (ValueError, OSError):
            return False

    # -- an order: preview, then place -------------------------------------------------
    def preview(
        self,
        intent: OrderIntent,
        risk_dollars: Decimal | None = None,
        replacing: Sequence[str] = (),
    ) -> Preview:
        """Every risk check on `intent`, nothing sent. With `risk_dollars`, a buy is sized to
        lose about that much at its stop-loss, capped at the most the sizing checks allow
        (`OrderGate.size_buy`, what `get_risk_limits` tells the agent). `replacing`: the exit
        orders Approve will cancel first, checked as gone."""
        try:
            gate = self._gate()
            account = gate.broker.account()
        except Exception as exc:
            return Preview(error=f"No broker: {_why(exc)}")
        if account.account_ref != intent.account_ref:
            return Preview(error=f"The broker is signed in to {account.account_ref} now.")
        note = ""
        if risk_dollars is not None:
            sized = self._size(gate, intent, risk_dollars)
            if isinstance(sized, str):
                return Preview(error=sized)
            intent, note = sized
        try:
            ticket = gate.check(intent, replacing=replacing)
        except Exception as exc:
            return Preview(intent, error=f"Couldn't check it: {_why(exc)}")
        return Preview(intent, ticket, account.equity, note)

    @staticmethod
    def _size(
        gate: OrderGate, intent: OrderIntent, risk_dollars: Decimal
    ) -> tuple[OrderIntent, str] | str:
        stop = intent.stop_loss
        if intent.side is not Side.BUY or stop is None:
            return "Sizing by $ at risk needs a buy with a stop-loss."
        if intent.instrument.asset_class is not AssetClass.EQUITY:
            return "Sizing by $ at risk is for stocks."
        sized = gate.size_buy(intent)
        if "error" in sized:
            return f"Couldn't size it: {sized['error']}."
        price = Decimal(str(sized["priced_at"]))
        per_share = price - stop
        if per_share <= 0:
            return f"The stop-loss {stop} is not below the price {price}."
        wanted = int((risk_dollars / per_share).to_integral_value(ROUND_FLOOR))
        most = int(sized["max_shares"])
        shares = min(wanted, most)
        if shares < 1:
            if wanted < 1:
                return (
                    f"${risk_dollars:,.2f} at risk is less than one share's risk "
                    f"(${per_share:,.2f} from {price} to the stop {stop})."
                )
            return f"The sizing checks allow no shares ({_words(sized['limited_by'])})."
        note = (
            f"Sized to risk ${risk_dollars:,.2f}: ${per_share:,.2f} a share from {price} to the "
            f"stop, so {wanted} share{'s' * (wanted != 1)}"
        )
        if shares < wanted:
            note += f", cut to {shares}, the most {_words(sized['limited_by'])} allows"
        return replace(intent, quantity=Decimal(shares)), note + "."

    def place(
        self,
        intent: OrderIntent,
        *,
        seen: Decimal | None,
        live_ok: bool = False,
        cancel_first: Sequence[str] = (),
        reviewed: Review | None = None,
    ) -> str:
        """Propose `intent` through the gate, approved by this click unless the account is
        live without `live_ok`, or the price moved more than 2% from `seen` (the price the
        preview showed). `cancel_first`: exit orders this one replaces, cancelled once it is
        approved, right before it is sent. `reviewed`: the reviewer's verdict the preview
        showed, used again rather than asking twice. The result is a sentence for the page."""
        try:
            gate = self._gate()
            account = gate.broker.account()
        except Exception as exc:
            return f"Not placed: {_why(exc)}."
        if account.account_ref != intent.account_ref:
            return f"Not placed: the broker is signed in to {account.account_ref} now."
        if gate.broker.mode != "paper" and not live_ok:
            return "Not placed: this is a live account; tick Real money to place it."
        refused: list[str] = []
        cancelled: list[Order] = []

        def approve(ticket: Ticket) -> bool:
            if ticket.mode != "paper" and not live_ok:
                refused.append("this is a live account; tick Real money to place it")
                return False
            moved = _moved(seen, ticket.ref_price or ticket.est_price)
            if moved:
                refused.append(moved)
                return False
            for order_id in cancel_first:
                try:
                    old = gate.cancel(order_id)
                except Exception as exc:
                    refused.append(f"the broker wouldn't cancel the old order: {_why(exc)}")
                    return False
                if old.status is not OrderStatus.CANCELED:
                    refused.append(
                        f"the old exit order ({_order_text(old)}) is {old.status.value} now"
                    )
                    return False
                cancelled.append(old)
            return True

        gate.standing = None  # the user's own click, never a rule's
        gate.approver = approve
        gate.approved_by = "web:local"
        symbol = describe_intent(intent)
        try:
            result = gate.propose(intent, replacing=cancel_first, reviewed=reviewed)
        except Exception as exc:
            return f"Not placed, the broker said {_why(exc)}.{_unprotected(symbol, cancelled)}"
        if result.outcome == "submitted" and result.order is not None:
            order = result.order
            text = f"Placed: order {order.order_id} is {order.status.value}."
            if order.status is OrderStatus.REJECTED:
                reason = order.broker_payload.get("reason")
                text += f" ({reason})" if reason else ""
                return text + _unprotected(symbol, cancelled)
            if cancelled:
                old = "; ".join(_order_text(o) for o in cancelled)
                text += f" It replaces {old}, now cancelled."
            return text
        if refused:
            return f"Not placed: {refused[0]}.{_unprotected(symbol, cancelled)}"
        return f"Not placed, {result.message}.{_unprotected(symbol, cancelled)}"

    # -- options -----------------------------------------------------------------------
    def options(self, symbol: str, today: date | None = None) -> OptionsView:
        """The nearest expiries' strikes around the price, when options are on and the feed
        serves chains."""
        if not self.allows(AssetClass.OPTION):
            return OptionsView(
                False,
                note='Options are off for this account: add "option" to asset_classes in '
                "risk.toml (Settings, Risk limits) to trade them.",
            )
        data = self._data()
        if data is None:
            return OptionsView(True, note="No market data, so no option chain.")
        if not isinstance(data, OptionsDataPort):
            return OptionsView(True, note="This data feed has no option chains.")
        today = today or datetime.now(UTC).astimezone(MARKET_TZ).date()
        try:
            with self._data_lock:
                spot = _spot(data, symbol)
                expiries = [d for d in data.option_expirations(symbol) if d >= today]
                out = []
                for expiry in expiries[:CHAIN_EXPIRIES]:
                    chain = data.option_chain(symbol, expiry)
                    out.append((expiry, _rows(chain, spot)))
        except Exception as exc:
            return OptionsView(True, note=f"Couldn't read the option chain: {_why(exc)}.")
        if not out:
            return OptionsView(True, spot, note=f"No listed options for {symbol}.")
        return OptionsView(True, spot, tuple(out))


def _rows(chain: Sequence[OptionQuote], spot: Decimal | None) -> tuple[ChainRow, ...]:
    by_strike: dict[Decimal, dict[str, OptionQuote]] = {}
    for q in chain:
        option = q.instrument.option
        if option is None:
            continue
        by_strike.setdefault(option.strike, {})[option.right.value] = q
    strikes = sorted(by_strike)
    if spot is not None:
        strikes = sorted(sorted(strikes, key=lambda k: abs(k - spot))[:CHAIN_STRIKES])
    else:
        mid = len(strikes) // 2
        strikes = strikes[max(mid - CHAIN_STRIKES // 2, 0) :][:CHAIN_STRIKES]
    return tuple(ChainRow(k, by_strike[k].get("call"), by_strike[k].get("put")) for k in strikes)


def _spot(data: MarketDataPort, symbol: str) -> Decimal | None:
    try:
        q = data.quote(Instrument(symbol))
    except Exception:
        return None
    return q.last or q.ask or q.bid


def _moved(seen: Decimal | None, now: Decimal | None) -> str | None:
    if seen is None or now is None or seen <= 0:
        return None
    move = abs(now - seen) / seen
    if move <= MAX_DRIFT:
        return None
    return (
        f"the price moved {move:.1%} since you reviewed it ({seen} to {now}); review the "
        "order again"
    )


def _unprotected(symbol: str, cancelled: Sequence[Order]) -> str:
    """What the user must know when the old exit orders are gone and nothing took their place."""
    if not cancelled:
        return ""
    old = "; ".join(_order_text(o) for o in cancelled)
    return (
        f" WARNING: {symbol} is unprotected now. Its old exit order ({old}) was cancelled "
        "and the new one was not placed. Add a stop on its page."
    )


def _order_text(o: Order) -> str:
    i = o.intent
    how = (
        f"stop {i.stop_price}"
        if i.stop_price is not None
        else limit_words(i)
        if i.limit_price is not None
        else "market"
    )
    qty = f"{(i.quantity - o.filled_quantity).normalize():f}"
    return f"{i.side.value} {qty} {describe_intent(i)} {how}"


def _words(name: str) -> str:
    return str(name).replace("_", " ")


def _why(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"
