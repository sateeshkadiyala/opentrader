"""Interactive Brokers for opentrader: a paper or live account through TWS or IB Gateway.

The connector speaks the TWS API through ib_async to a TWS or IB Gateway the user runs and
logs in to themselves, so opentrader never sees an IBKR password. It serves the broker port
only (quotes and bars come from the data feed, Yahoo Finance by default), for US stocks and
options. `ibkr:paper` refuses to open unless every account the login manages is a paper
account (ids starting DU or DF); `ibkr:live` refuses unless none is, and its orders stay
blocked until live trading is turned on for it (`opentrader live enable ibkr:live`).

ib_async runs on asyncio. Every call goes to one private event loop thread, where the IB
connection lives, so the terminal chat, the web UI and the signal loop can all use it.

Order ids: each order opentrader places carries an `orderRef` (ot-...), which IBKR keeps across
sessions, and that is its id here; a bracket's legs are `<ref>/stop` and `<ref>/target`.
Orders placed elsewhere (TWS itself) go by their permanent id.
"""

from __future__ import annotations

import asyncio
import threading
import uuid
from collections.abc import Callable, Mapping
from concurrent.futures import TimeoutError as FutureTimeout
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from opentrader.connectors import AuthField, ConnectorDescriptor, Mode, ValidationResult
from opentrader.core import (
    Account,
    ApprovedOrder,
    AssetClass,
    Instrument,
    Order,
    OrderIntent,
    OrderStatus,
    OrderType,
    Port,
    Position,
    Side,
    TimeInForce,
    is_option_symbol,
    multiplier,
    resolve_instrument,
)

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 4002  # IB Gateway's paper port; TWS paper is 7497
DEFAULT_PORTS = {"paper": DEFAULT_PORT, "live": 4001}  # TWS live is 7496
DEFAULT_CLIENT_ID = 17
CALL_TIMEOUT = 20.0
CONNECT_TIMEOUT = 8.0
CLIENT_ID_TRIES = 5  # client ids tried, from the configured one up
SUBMIT_WAIT = 3.0  # seconds to wait for IBKR to accept or refuse a new order
PAPER_PREFIXES = ("DU", "DF")

STATUSES = {
    "PendingSubmit": OrderStatus.PENDING,
    "ApiPending": OrderStatus.PENDING,
    "PreSubmitted": OrderStatus.OPEN,  # accepted and waiting: a held bracket leg, a queued order
    "Submitted": OrderStatus.OPEN,
    "ApiUpdate": OrderStatus.OPEN,
    "PendingCancel": OrderStatus.OPEN,
    "Filled": OrderStatus.FILLED,
    "Cancelled": OrderStatus.CANCELED,
    "ApiCancelled": OrderStatus.CANCELED,
    "Inactive": OrderStatus.REJECTED,
    "ValidationError": OrderStatus.REJECTED,
}
ORDER_TYPES = {"MKT": OrderType.MARKET, "LMT": OrderType.LIMIT, "STP": OrderType.STOP}
ORDER_TYPES.update({"STP LMT": OrderType.STOP_LIMIT})
IB_TYPES = {v: k for k, v in ORDER_TYPES.items()}
LEG_SUFFIXES = ("/stop", "/target")
DONE_STATES = ("Filled", "Cancelled", "ApiCancelled", "Inactive")


class IbkrError(RuntimeError):
    pass


def _dec(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        d = Decimal(str(value))
    except InvalidOperation:
        return None
    return d if d.is_finite() else None


def _price(value: Any) -> Decimal | None:
    d = _dec(value)
    return d if d is not None and d > 0 else None  # ib_async uses nan or -1 for "unset"


# -- the event loop thread ----------------------------------------------------------------


class _Loop:
    """One asyncio loop on a daemon thread for every IBKR connection in the process.
    ib_async caches the first loop it sees, so there must only ever be this one."""

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._main, name="opentrader-ibkr", daemon=True)
        self._thread.start()

    def _main(self) -> None:
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def run(self, fn: Callable[[], Any], timeout: float = CALL_TIMEOUT) -> Any:
        """Run `fn` on the loop thread; await its result if it is a coroutine."""
        if threading.current_thread() is self._thread:
            raise RuntimeError("IBKR calls can't be made from the IBKR loop itself")

        async def call() -> Any:
            result = fn()
            if asyncio.iscoroutine(result) or isinstance(result, asyncio.Future):
                result = await result
            return result

        future = asyncio.run_coroutine_threadsafe(call(), self.loop)
        try:
            return future.result(timeout)
        except FutureTimeout:
            future.cancel()
            raise IbkrError(f"IBKR gave no answer within {timeout:.0f}s") from None


_loop: _Loop | None = None
_loop_lock = threading.Lock()


def _shared_loop() -> _Loop:
    global _loop
    with _loop_lock:
        if _loop is None:
            _loop = _Loop()
        return _loop


def _default_ib() -> Any:
    from ib_async import IB

    return IB()


# -- contracts --------------------------------------------------------------------------


def contract_for(instrument: Instrument) -> Any:
    """The ib_async contract for a stock or an OCC option symbol."""
    from ib_async import Contract, Stock

    if instrument.option is not None:
        o = instrument.option
        # IBKR's local symbol is the OCC symbol with the root padded to six characters.
        local = f"{o.underlying:<6}{instrument.symbol[len(o.underlying) :]}"
        return Contract(secType="OPT", localSymbol=local, exchange="SMART", currency="USD")
    if instrument.asset_class is not AssetClass.EQUITY:
        raise ValueError(f"the IBKR connector doesn't trade {instrument.asset_class.value} yet")
    return Stock(instrument.symbol, "SMART", "USD")


def instrument_of(contract: Any) -> Instrument:
    sec = getattr(contract, "secType", "STK")
    if sec == "STK":
        return Instrument(contract.symbol, AssetClass.EQUITY)
    if sec == "OPT":
        occ = (contract.localSymbol or "").replace(" ", "")
        if not is_option_symbol(occ):
            raise ValueError(f"option {contract.localSymbol!r} has no OCC symbol")
        return resolve_instrument(occ)
    raise ValueError(f"IBKR {sec} contracts aren't supported")


# -- the adapter ------------------------------------------------------------------------


class IbkrAdapter:
    mode: Literal["paper", "live"] = "paper"

    def __init__(
        self,
        *,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        client_id: int = DEFAULT_CLIENT_ID,
        account: str | None = None,
        account_label: str = "paper",
        mode: Literal["paper", "live"] = "paper",
        ib_factory: Callable[[], Any] = _default_ib,
        timeout: float = CALL_TIMEOUT,
        submit_wait: float = SUBMIT_WAIT,
    ) -> None:
        self._loop = _shared_loop()
        self._host, self._port, self._client_id = host, port, client_id
        self._timeout, self._submit_wait = timeout, submit_wait
        self.account_ref = f"ibkr:{account_label}"
        self.mode = mode
        self._ib = self._loop.run(ib_factory)
        self._lock = threading.Lock()
        self.account_id = ""
        self._connect()
        accounts = list(self._call(lambda: self._ib.managedAccounts()))
        live = [a for a in accounts if not a.startswith(PAPER_PREFIXES)]
        if mode == "paper" and (not accounts or live):
            self.close()
            raise IbkrError(
                "this IBKR login manages live accounts; use ibkr:live for those, or log TWS "
                "or IB Gateway in to paper trading"
            )
        if mode == "live" and (not live or len(live) != len(accounts)):
            self.close()
            raise IbkrError(
                "this IBKR login manages paper accounts; use ibkr:paper for those, or log TWS "
                "or IB Gateway in with your live username"
            )
        if account and account not in accounts:
            self.close()
            raise IbkrError(f"account {account} isn't one this login manages ({accounts})")
        self.account_id = account or accounts[0]
        if len(accounts) > 1:
            # ib_async streams portfolio items only for a subscribed account, and subscribes
            # by itself on connect only when the login manages a single account.
            self._call(lambda: self._ib.reqAccountUpdatesAsync(self.account_id))

    # -- plumbing ------------------------------------------------------------------------
    def _connect(self) -> None:
        """Connect with the configured client id, or the next free one: TWS allows one
        connection per client id, and the web UI and its signal loop each hold one."""
        last: BaseException | None = None
        for client_id in range(self._client_id, self._client_id + CLIENT_ID_TRIES):
            try:
                self._loop.run(
                    lambda cid=client_id: self._ib.connectAsync(
                        self._host,
                        self._port,
                        clientId=cid,
                        timeout=CONNECT_TIMEOUT,
                        account=self.account_id,  # "" on the first connect
                    ),
                    CONNECT_TIMEOUT + 5,
                )
            except (TimeoutError, IbkrError) as exc:  # the id is taken, or TWS is slow
                last = exc
                continue
            except (ConnectionError, OSError) as exc:  # nothing listening: no point retrying
                last = exc
                break
            self._client_id = client_id
            return
        raise IbkrError(
            f"could not reach TWS or IB Gateway at {self._host}:{self._port} "
            f"({last or 'timed out'}); is it running, logged in to {self.mode} trading, "
            "with the API enabled?"
        ) from None

    def _call(self, fn: Callable[[], Any], timeout: float | None = None) -> Any:
        """Run on the IB loop, reconnecting first if TWS dropped the connection (it restarts
        every night)."""
        with self._lock:
            if not self._loop.run(lambda: self._ib.isConnected()):
                self._connect()
            return self._loop.run(fn, timeout or self._timeout)

    def close(self) -> None:
        try:
            self._loop.run(lambda: self._ib.disconnect(), 5)
        except Exception:
            pass

    # -- BrokerPort ----------------------------------------------------------------------
    def account(self) -> Account:
        values = self._call(lambda: self._ib.accountValues(self.account_id))
        found: dict[str, Decimal] = {}
        currency = "USD"
        for v in values:
            if v.account != self.account_id or v.currency in ("", "BASE"):
                continue
            if v.tag in ("NetLiquidation", "TotalCashValue", "BuyingPower"):
                amount = _dec(v.value)
                if amount is not None:
                    found[v.tag] = amount
                    currency = v.currency
        return Account(
            self.account_ref,
            currency,
            found.get("TotalCashValue", Decimal(0)),
            found.get("NetLiquidation", Decimal(0)),
            max(found.get("BuyingPower", Decimal(0)), Decimal(0)),
            account_number=self.account_id,
        )

    def positions(self) -> list[Position]:
        items = self._call(lambda: self._ib.portfolio(self.account_id))
        out = []
        for item in items:
            qty = _dec(item.position) or Decimal(0)
            if not qty:
                continue
            try:
                inst = instrument_of(item.contract)
            except ValueError:
                continue  # futures, forex and the like: not opentrader's to manage yet
            # IBKR's average cost is per contract for options; opentrader's is per share.
            avg = (_dec(item.averageCost) or Decimal(0)) / multiplier(inst)
            out.append(Position(self.account_ref, inst, qty, avg, _dec(item.marketValue)))
        return out

    def _trades(self) -> list[Any]:
        """This connection's orders plus the open orders of every other client on the login
        (TWS itself, the web UI's or signal loop's connection): ib_async keeps only its own
        client's orders in sync. Another client's order that is no longer open is left out,
        since its last status here is stale."""

        async def fetch() -> list[Any]:
            fresh = {id(t) for t in await self._ib.reqAllOpenOrdersAsync()}
            return [
                t
                for t in self._ib.trades()
                if t.order.clientId == self._client_id
                or id(t) in fresh
                or t.orderStatus.status in DONE_STATES
            ]

        return self._call(fetch)

    def orders(self, status: OrderStatus | None = None) -> list[Order]:
        trades = self._trades()
        by_ib_id = {(t.order.clientId, t.order.orderId): t for t in trades}
        out = []
        for trade in trades:
            if trade.order.account and trade.order.account != self.account_id:
                continue
            try:
                order = self._order(trade, by_ib_id)
            except (ValueError, ArithmeticError):
                continue  # an order opentrader can't describe must not break the listing
            if status is None or order.status is status:
                out.append(order)
        return out

    def submit(self, order: ApprovedOrder) -> Order:
        if not isinstance(order, ApprovedOrder):
            raise TypeError("IbkrAdapter.submit needs an ApprovedOrder from the governance layer")
        intent = order.intent
        if intent.legs:
            raise ValueError(
                "the IBKR connector takes no spreads yet (Alpaca and paper accounts do)"
            )
        contract = contract_for(intent.instrument)
        if intent.instrument.option is not None and intent.bracketed:
            raise ValueError("opentrader attaches no stop-loss or take-profit to options")
        ref = f"ot-{uuid.uuid4().hex[:20]}"

        def place() -> Any:
            return self._place(contract, intent, ref)

        trade = self._call(place, self._timeout + self._submit_wait)
        if trade is None:
            return Order(
                ref,
                intent,
                OrderStatus.REJECTED,
                submitted_at=datetime.now(UTC),
                broker_payload={"reason": f"IBKR doesn't know {intent.instrument.symbol}"},
            )
        return self._order(trade, {}, intent)

    async def _place(self, contract: Any, intent: OrderIntent, ref: str) -> Any:
        """On the IB loop: qualify the contract, place the order (and its legs) and wait
        briefly for IBKR to accept or refuse it."""
        from ib_async import Order as IbOrder

        qualified = await self._ib.qualifyContractsAsync(contract)
        if not qualified or qualified[0] is None:
            return None
        contract = qualified[0]
        action = "BUY" if intent.side is Side.BUY else "SELL"
        qty = float(intent.quantity)
        tif = "GTC" if intent.time_in_force is TimeInForce.GTC else "DAY"
        if intent.instrument.option is not None:
            tif = "DAY"
        parent = IbOrder(
            action=action,
            totalQuantity=qty,
            orderType=IB_TYPES[intent.order_type],
            tif=tif,
            account=self.account_id,
            orderRef=ref,
            transmit=not intent.bracketed,
        )
        if intent.limit_price is not None:
            parent.lmtPrice = float(intent.limit_price)
        if intent.stop_price is not None:
            parent.auxPrice = float(intent.stop_price)
        legs = []
        if intent.bracketed:
            parent.orderId = self._ib.client.getReqId()
            # The legs follow the parent as attached orders: IBKR holds them until the buy
            # fills and cancels the other when one fills.
            if intent.take_profit is not None:
                legs.append(
                    IbOrder(
                        action="SELL",
                        totalQuantity=qty,
                        orderType="LMT",
                        lmtPrice=float(intent.take_profit),
                        tif="GTC",
                        orderRef=f"{ref}/target",
                    )
                )
            if intent.stop_loss is not None:
                legs.append(
                    IbOrder(
                        action="SELL",
                        totalQuantity=qty,
                        orderType="STP",
                        auxPrice=float(intent.stop_loss),
                        tif="GTC",
                        orderRef=f"{ref}/stop",
                    )
                )
            for i, leg in enumerate(legs):
                leg.parentId = parent.orderId
                leg.account = self.account_id
                leg.transmit = i == len(legs) - 1
        trade = self._ib.placeOrder(contract, parent)
        for leg in legs:
            self._ib.placeOrder(contract, leg)
        deadline = asyncio.get_running_loop().time() + self._submit_wait
        while trade.orderStatus.status in ("PendingSubmit", "ApiPending"):
            if asyncio.get_running_loop().time() > deadline:
                break
            await asyncio.sleep(0.05)
        return trade

    def cancel(self, order_id: str) -> Order:
        """Cancel an order. One another client placed can be canceled only from client id 0
        (TWS's own orders) or the master client id set in TWS's API settings; IBKR refuses it
        otherwise and the order stays open."""
        trades = self._trades()
        by_ib_id = {(t.order.clientId, t.order.orderId): t for t in trades}
        trade = next((t for t in trades if _order_id(t) == order_id), None)
        if trade is None:
            raise LookupError(f"no IBKR order {order_id!r}")
        if trade.orderStatus.status not in DONE_STATES:

            async def cancel() -> None:
                self._ib.cancelOrder(trade.order)
                for _ in range(int(self._submit_wait / 0.05)):
                    if trade.orderStatus.status in ("Cancelled", "ApiCancelled", "Filled"):
                        return
                    await asyncio.sleep(0.05)

            self._call(cancel, self._timeout + self._submit_wait)
        return self._order(trade, by_ib_id)

    # -- mapping -------------------------------------------------------------------------
    def _order(
        self, trade: Any, by_ib_id: Mapping[tuple[int, int], Any], intent: OrderIntent | None = None
    ) -> Order:
        o, st = trade.order, trade.orderStatus
        status = STATUSES.get(st.status, OrderStatus.OPEN)
        filled = _dec(st.filled) or Decimal(0)
        if status is OrderStatus.OPEN and filled > 0:
            status = OrderStatus.PARTIALLY_FILLED
        payload: dict[str, Any] = {"ibkr_status": st.status, "perm_id": o.permId}
        problems = [e.message for e in trade.log if getattr(e, "errorCode", 0)]
        if problems:
            payload["reason"] = problems[-1]
        if intent is None:
            intent = self._intent_from(trade)
        parent_id = None
        ref = o.orderRef or ""
        if ref.endswith(LEG_SUFFIXES):
            parent_id = ref.rsplit("/", 1)[0]
        elif o.parentId:
            parent = by_ib_id.get((o.clientId, o.parentId))
            parent_id = _order_id(parent) if parent is not None else None
        submitted = trade.log[0].time if trade.log else None
        return Order(
            _order_id(trade),
            intent,
            status,
            filled,
            _price(st.avgFillPrice) if filled else None,
            submitted,
            payload,
            parent_id=parent_id,
        )

    def _intent_from(self, trade: Any) -> OrderIntent:
        o = trade.order
        kind = ORDER_TYPES.get(o.orderType)
        if kind is None:  # trailing stops and the rest: describe what can be described
            kind = (
                OrderType.STOP
                if "STP" in o.orderType or "TRAIL" in o.orderType
                else OrderType.MARKET
            )
        limit, stop = _price(o.lmtPrice), _price(o.auxPrice)
        if kind is OrderType.STOP_LIMIT and (limit is None or stop is None):
            kind = OrderType.LIMIT if limit is not None else OrderType.STOP
        if kind is OrderType.LIMIT and limit is None:
            kind = OrderType.MARKET
        if kind is OrderType.STOP and stop is None:
            kind = OrderType.MARKET
        tif = TimeInForce.GTC if o.tif == "GTC" else TimeInForce.DAY
        return OrderIntent(
            self.account_ref,
            instrument_of(trade.contract),
            Side.BUY if o.action == "BUY" else Side.SELL,
            _dec(o.totalQuantity) or Decimal(0),
            kind,
            limit_price=limit if kind in (OrderType.LIMIT, OrderType.STOP_LIMIT) else None,
            stop_price=stop if kind in (OrderType.STOP, OrderType.STOP_LIMIT) else None,
            time_in_force=tif,
            source="broker" if not (o.orderRef or "").startswith("ot-") else "opentrader",
        )


def _order_id(trade: Any) -> str:
    o = trade.order
    if (o.orderRef or "").startswith("ot-"):
        return o.orderRef
    if o.permId:
        return str(o.permId)
    return f"{o.clientId}.{o.orderId}"


class IbkrConnector:
    descriptor = ConnectorDescriptor(
        id="ibkr",
        title="Interactive Brokers",
        ports=frozenset({Port.BROKER}),
        asset_classes=frozenset({AssetClass.EQUITY, AssetClass.OPTION}),
        modes=frozenset({"paper", "live"}),
        auth_fields=(
            AuthField(
                "host", "TWS or IB Gateway host", required=False, help=f"default {DEFAULT_HOST}"
            ),
            AuthField(
                "port",
                "API port",
                required=False,
                help="default 4002 for paper, 4001 for live (IB Gateway); TWS uses 7497 "
                "for paper, 7496 for live",
            ),
            AuthField(
                "client_id",
                "API client id",
                required=False,
                help=f"default {DEFAULT_CLIENT_ID}; each running opentrader needs its own",
            ),
            AuthField(
                "account_id",
                "Account id",
                required=False,
                help="such as DU1234567 (paper) or U1234567 (live); default: the first one",
            ),
        ),
        description="US stocks and options on an IBKR paper or live account, through TWS or "
        "IB Gateway running on this machine.",
        docs_url="https://www.interactivebrokers.com/campus/ibkr-api-page/twsapi-doc/",
    )

    def __init__(self, ib_factory: Callable[[], Any] = _default_ib) -> None:
        self._ib_factory = ib_factory  # tests inject a fake IB here
        # One connection per account and process: every chat in the web UI shares it.
        self._open: dict[tuple[Any, ...], IbkrAdapter] = {}
        self._open_lock = threading.Lock()

    def open(self, credentials: Mapping[str, str], mode: Mode, **context: Any) -> IbkrAdapter:
        if mode not in DEFAULT_PORTS:
            raise ValueError(f"unknown IBKR mode {mode!r}; use ibkr:paper or ibkr:live")
        try:
            port = int(credentials.get("port") or DEFAULT_PORTS[mode])
            client_id = int(credentials.get("client_id") or DEFAULT_CLIENT_ID)
        except ValueError:
            raise ValueError("the IBKR port and client id must be whole numbers") from None
        host = credentials.get("host") or DEFAULT_HOST
        account_id = credentials.get("account_id") or None
        label = context.get("account") or "default"
        key = (mode, host, port, client_id, account_id, label)
        with self._open_lock:
            adapter = self._open.get(key)
            if adapter is None:
                adapter = IbkrAdapter(
                    host=host,
                    port=port,
                    client_id=client_id,
                    account=account_id,
                    account_label=label,
                    mode=mode,
                    ib_factory=self._ib_factory,
                )
                self._open[key] = adapter
            return adapter

    def validate(
        self, credentials: Mapping[str, str], mode: Mode, **context: Any
    ) -> ValidationResult:
        try:
            adapter = self.open(credentials, mode, **context)
        except Exception as exc:
            return ValidationResult(ok=False, error=f"{type(exc).__name__}: {exc}")
        identity = f"IBKR {adapter.mode} account {adapter.account_id}"
        return ValidationResult(ok=True, identity=identity)


__all__ = ["IbkrAdapter", "IbkrConnector", "IbkrError", "contract_for", "instrument_of"]
