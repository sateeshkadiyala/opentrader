"""Interactive Brokers for opentrader: a paper or live account through TWS or IB Gateway.

The connector speaks the TWS API through ib_async to a TWS or IB Gateway the user runs and
logs in to themselves, so opentrader never sees an IBKR password. One adapter serves the
broker and market data ports, for US stocks and options. `ibkr:paper` refuses to open unless
every account the login manages is a paper account (ids starting DU or DF); `ibkr:live`
refuses unless none is, and its orders stay blocked until live trading is turned on for it
(`opentrader live enable ibkr:live`).

Market data: quotes are snapshots, bars come from IBKR's historical data, and option chains
from its contract details. IBKR sends live data where the login has a market data
subscription and delayed data (15 minutes behind) where it hasn't. A delayed quote is
stamped 15 minutes before it arrived, so the quote-age risk check sees how old it is, and
`delayed` says the last quote was one. Without a subscription or delayed data a call fails
with a plain message, as it does when IBKR paces (throttles) data requests.

ib_async runs on asyncio. Every call goes to one private event loop thread, where the IB
connection lives, so the terminal chat, the web UI and the signal loop can all use it.

Order ids: each order opentrader places carries an `orderRef` (ot-...), which IBKR keeps across
sessions, and that is its id here; a bracket's legs are `<ref>/stop` and `<ref>/target`.
Orders placed elsewhere (TWS itself) go by their permanent id.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import TimeoutError as FutureTimeout
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Literal
from zoneinfo import ZoneInfo

from opentrader.connectors import AuthField, ConnectorDescriptor, Mode, ValidationResult
from opentrader.core import (
    Account,
    ApprovedOrder,
    AssetClass,
    Bar,
    Instrument,
    OptionQuote,
    Order,
    OrderIntent,
    OrderStatus,
    OrderType,
    Port,
    Position,
    Quote,
    Side,
    Timeframe,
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

# Market data. Type 4 asks for live data where the login is subscribed and delayed data where
# it isn't, and for the last values ("frozen") once the market has closed.
MARKET_DATA_TYPE = 4
DELAYED_TYPES = (3, 4)  # how IBKR marks a delayed ticker
DELAY = timedelta(minutes=15)  # how far behind IBKR's delayed US data is
HISTORY_TIMEOUT = 45.0  # seconds IBKR may take over one historical data request
CHAIN_TIMEOUT = 90.0  # a chain is many snapshots
SNAPSHOT_BATCH = 40  # snapshots asked for at once; IBKR allows about 100 lines of data
CHAIN_STRIKES = 40  # strikes nearest the price quoted on a chain (the chain tool asks <= 40)
MARKET_TZ = ZoneInfo("America/New_York")
BAR_SIZES = {
    Timeframe.M1: "1 min",
    Timeframe.M5: "5 mins",
    Timeframe.M15: "15 mins",
    Timeframe.H1: "1 hour",
    Timeframe.D1: "1 day",
    Timeframe.W1: "1 week",
}
# IBKR's codes for data the login isn't subscribed to, or delayed data that is turned off
NO_SUBSCRIPTION = frozenset({354, 10089, 10090, 10091, 10168})
COMPETING_SESSION = 10197  # the login's data goes to another session (TWS, the mobile app)
NOTICES = frozenset({10167})  # "displaying delayed market data": the ticker says so as well


class IbkrError(RuntimeError):
    pass


def _data_error(symbol: str, code: int, message: str) -> Exception:
    """A plain message for an IBKR market data error. IBKR's text names the contract and the
    exchange, not the login; only a short piece of it is ever kept."""
    text = message.lower()
    if code in (100, 420) or "pacing" in text:
        return IbkrError(
            "IBKR is pacing market data requests (too many in a short time); wait a minute "
            "and try again"
        )
    if code == COMPETING_SESSION:
        return IbkrError(
            "IBKR is sending this login's market data to another session logged in with the "
            "same username (TWS or the mobile app); log out there, or log IB Gateway in "
            "as a second user, to get data here"
        )
    if code in NO_SUBSCRIPTION or "not subscribed" in text or "permission" in text:
        return IbkrError(
            f"this IBKR login has no market data subscription for {symbol} (and no delayed "
            "data for it); subscribe in IBKR's Client Portal under Settings > Market Data "
            "Subscriptions, or choose another feed with --data"
        )
    if code == 200 or "no data" in text or "no security definition" in text:
        return LookupError(f"no IBKR data for {symbol}")
    return IbkrError(f"IBKR couldn't serve data for {symbol} (error {code}: {message[:160]})")


def _aware(when: datetime) -> datetime:
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def _duration(start: datetime, end: datetime) -> str:
    """IBKR's duration string for a window: seconds up to a day, then days, then years."""
    seconds = max(int((end - start).total_seconds()), 60)
    if seconds <= 86400:
        return f"{seconds} S"
    days = -(-seconds // 86400)
    if days <= 365:
        return f"{days} D"
    return f"{-(-days // 365)} Y"


def _problem(symbol: str, errors: list[tuple[int, str]], otherwise: Exception) -> Exception:
    return _data_error(symbol, *errors[-1]) if errors else otherwise


def _bar_time(value: Any) -> datetime | None:
    """A bar's time: intraday bars come as UTC datetimes, daily and weekly ones as dates,
    stamped here at midnight New York time as the other feeds stamp them."""
    if isinstance(value, datetime):
        return _aware(value)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=MARKET_TZ)
    return None


def _reference(ticker: Any) -> float | None:
    """A ticker's price to centre a chain on: the last trade, else the middle of the quote."""
    last, bid, ask = _price(ticker.last), _price(ticker.bid), _price(ticker.ask)
    if last is not None:
        return float(last)
    if bid is not None and ask is not None:
        return float((bid + ask) / 2)
    side = bid or ask
    return float(side) if side else None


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


def _count(value: Any) -> Decimal | None:
    """A quantity, or None for ib_async's "unset" (nan, or the largest float)."""
    d = _dec(value)
    return d if d is not None and 0 < d < Decimal("1e300") else None


def _filled(executions: Sequence[Any]) -> tuple[Decimal, Decimal | None]:
    """Shares filled and their average price, added up from an order's executions."""
    shares, cost = Decimal(0), Decimal(0)
    for fill in executions:
        size, price = _count(fill.execution.shares), _price(fill.execution.price)
        if size is not None and price is not None:
            shares += size
            cost += size * price
    return shares, (cost / shares if shares else None)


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
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._loop = _shared_loop()
        self._clock = clock
        self.delayed = False  # whether the last quote IBKR sent was delayed
        self._qualified: dict[str, Any] = {}  # symbol -> its qualified contract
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

            def connect(cid: int = client_id) -> Any:
                return self._ib.connectAsync(
                    self._host,
                    self._port,
                    clientId=cid,
                    timeout=CONNECT_TIMEOUT,
                    account=self.account_id,  # "" on the first connect
                )

            try:
                self._loop.run(connect, CONNECT_TIMEOUT + 5)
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

    def find(self, client_id: str) -> Order | None:
        return next((o for o in self.orders() if o.order_id == client_id), None)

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
        ref = order.client_id  # IBKR keeps it as the orderRef, opentrader's order id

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

    # -- MarketDataPort ------------------------------------------------------------------
    def quote(self, instrument: Instrument) -> Quote:
        symbol = instrument.symbol
        contract = contract_for(instrument)

        async def fetch() -> Any:
            qualified = await self._qualify(contract)
            if qualified is None:
                return None
            (ticker,) = await self._snapshots([qualified])
            return ticker

        ticker, errors = self._data(fetch)
        if ticker is None:
            raise _problem(symbol, errors, LookupError(f"IBKR doesn't know {symbol}"))
        bid, ask, last = _price(ticker.bid), _price(ticker.ask), _price(ticker.last)
        if bid is None and ask is None and last is None:
            raise _problem(symbol, errors, LookupError(f"no price for {symbol} from IBKR"))
        ts, self.delayed = self._stamp(ticker)
        return Quote(instrument, bid=bid, ask=ask, last=last, ts=ts)

    def bars(
        self, instrument: Instrument, timeframe: Timeframe, start: datetime, end: datetime
    ) -> list[Bar]:
        symbol = instrument.symbol
        contract = contract_for(instrument)
        start, end = _aware(start), _aware(end)
        now = self._clock()
        # IBKR counts the window back from its end; an end still to come is "now" ("").
        until: datetime | str = "" if end >= now else end.astimezone(UTC)
        duration = _duration(start, min(end, now))

        async def fetch() -> Any:
            qualified = await self._qualify(contract)
            if qualified is None:
                return None
            return await self._ib.reqHistoricalDataAsync(
                qualified,
                until,
                duration,
                BAR_SIZES[timeframe],
                "TRADES",
                True,  # regular trading hours only, as the other feeds' bars are
                2,  # intraday bar times as UTC datetimes
                timeout=HISTORY_TIMEOUT,
            )

        rows, errors = self._data(fetch, HISTORY_TIMEOUT + 5)
        if rows is None:
            raise _problem(symbol, errors, LookupError(f"IBKR doesn't know {symbol}"))
        daily = timeframe in (Timeframe.D1, Timeframe.W1)
        first, last = start.astimezone(MARKET_TZ).date(), end.astimezone(MARKET_TZ).date()
        bars = []
        for row in rows:
            ts = _bar_time(row.date)
            o, h, low, c = (_dec(getattr(row, k)) for k in ("open", "high", "low", "close"))
            if ts is None or o is None or h is None or low is None or c is None:
                continue
            if not (first <= ts.date() <= last if daily else start <= ts <= end):
                continue
            volume = max(_dec(row.volume) or Decimal(0), Decimal(0))  # -1: none reported
            bars.append(Bar(instrument, timeframe, ts, o, h, low, c, volume))
        if not bars and errors:
            raise _problem(symbol, errors, LookupError(f"no IBKR bars for {symbol}"))
        return sorted(bars, key=lambda bar: bar.ts)

    def option_expirations(self, underlying: str) -> list[date]:
        from ib_async import Stock

        symbol = underlying.strip().upper()

        async def fetch() -> Any:
            stock = await self._qualify(Stock(symbol, "SMART", "USD"))
            if stock is None:
                return None
            return await self._ib.reqSecDefOptParamsAsync(
                stock.symbol, "", stock.secType, stock.conId
            )

        chains, errors = self._data(fetch)
        if chains is None:
            raise _problem(symbol, errors, LookupError(f"IBKR doesn't know {symbol}"))
        dates: set[date] = set()
        for chain in chains:
            if chain.tradingClass != symbol:
                continue  # contracts adjusted after a split or merger, under another class
            for when in chain.expirations:
                try:
                    dates.add(datetime.strptime(when, "%Y%m%d").date())
                except ValueError:
                    continue
        if not dates and errors:
            raise _problem(symbol, errors, LookupError(f"no IBKR options for {symbol}"))
        return sorted(dates)

    def option_chain(self, underlying: str, expiry: date) -> list[OptionQuote]:
        """The contracts of one expiry, quoted for the strikes nearest the stock's price (a
        whole chain would take hundreds of snapshots)."""
        from ib_async import Option, Stock

        symbol = underlying.strip().upper()

        async def fetch() -> Any:
            stock = await self._qualify(Stock(symbol, "SMART", "USD"))
            if stock is None:
                return None
            details = await self._ib.reqContractDetailsAsync(
                Option(
                    symbol,
                    expiry.strftime("%Y%m%d"),
                    exchange="SMART",
                    currency="USD",
                    tradingClass=symbol,
                )
            )
            contracts = [d.contract for d in details or [] if d.contract is not None]
            if not contracts:
                return []
            (spot,) = await self._snapshots([stock])
            strikes = sorted({c.strike for c in contracts})
            price = _reference(spot)
            if price is not None:
                near = sorted(strikes, key=lambda k: abs(k - price))[:CHAIN_STRIKES]
            else:
                middle = len(strikes) // 2
                near = strikes[max(middle - CHAIN_STRIKES // 2, 0) :][:CHAIN_STRIKES]
            wanted = set(near)
            return await self._snapshots([c for c in contracts if c.strike in wanted])

        tickers, errors = self._data(fetch, CHAIN_TIMEOUT)
        if tickers is None:
            raise _problem(symbol, errors, LookupError(f"IBKR doesn't know {symbol}"))
        out = []
        for ticker in tickers:
            try:
                inst = instrument_of(ticker.contract)
            except ValueError:
                continue
            greeks = ticker.modelGreeks
            volume = _dec(ticker.volume)
            out.append(
                OptionQuote(
                    inst,
                    bid=_price(ticker.bid),
                    ask=_price(ticker.ask),
                    last=_price(ticker.last),
                    volume=int(volume) if volume is not None and volume >= 0 else None,
                    implied_volatility=_dec(greeks.impliedVol) if greeks else None,
                    delta=_dec(greeks.delta) if greeks else None,
                    ts=self._stamp(ticker)[0],
                )
            )
        if errors and all(q.bid is None and q.ask is None and q.last is None for q in out):
            raise _problem(symbol, errors, LookupError(f"no IBKR prices for {symbol} options"))
        return sorted(out, key=lambda q: q.instrument.symbol)

    def _data(
        self, fn: Callable[[], Any], timeout: float | None = None
    ) -> tuple[Any, list[tuple[int, str]]]:
        """Run a data request on the IB loop with the errors IBKR sent while it ran: ib_async
        ends a failed request with an empty answer and says why only in an event."""
        errors: list[tuple[int, str]] = []

        def on_error(req_id: int, code: int, message: str, contract: Any = None) -> None:
            if req_id != -1 and code not in NOTICES and not 2100 <= code < 2200:
                errors.append((code, message))

        async def run() -> Any:
            self._ib.errorEvent += on_error
            try:
                return await fn()
            finally:
                self._ib.errorEvent -= on_error

        return self._call(run, timeout), errors

    async def _qualify(self, contract: Any) -> Any | None:
        key = f"{contract.secType}:{contract.localSymbol or contract.symbol}"
        if key not in self._qualified:
            qualified = await self._ib.qualifyContractsAsync(contract)
            if not qualified or qualified[0] is None:
                return None
            self._qualified[key] = qualified[0]
        return self._qualified[key]

    async def _snapshots(self, contracts: list[Any]) -> list[Any]:
        # The data type belongs to the connection, so it is set again after a reconnect.
        self._ib.reqMarketDataType(MARKET_DATA_TYPE)
        out: list[Any] = []
        for i in range(0, len(contracts), SNAPSHOT_BATCH):
            out += await self._ib.reqTickersAsync(*contracts[i : i + SNAPSHOT_BATCH])
        return out

    def _stamp(self, ticker: Any) -> tuple[datetime, bool]:
        """When a ticker's prices were current, and whether they are delayed. ib_async doesn't
        read IBKR's delayed timestamps, so a delayed ticker is stamped 15 minutes before it
        arrived: never as fresh as a live one."""
        arrived = _aware(ticker.time) if ticker.time else self._clock()
        if ticker.marketDataType in DELAYED_TYPES:
            return arrived - DELAY, True
        if _price(ticker.bid) is None and _price(ticker.ask) is None and ticker.lastTimestamp:
            return min(arrived, _aware(ticker.lastTimestamp)), False  # a last trade alone
        return arrived, False

    # -- mapping -------------------------------------------------------------------------
    def _order(
        self, trade: Any, by_ib_id: Mapping[tuple[int, int], Any], intent: OrderIntent | None = None
    ) -> Order:
        o, st = trade.order, trade.orderStatus
        status = STATUSES.get(st.status, OrderStatus.OPEN)
        executions = getattr(trade, "fills", None) or []
        filled = _dec(st.filled) or Decimal(0)
        average = _price(st.avgFillPrice)
        if not filled:
            # an order that completed while we were away comes back (ib_async's
            # completedOrder) with only its status: the quantity is on the order itself,
            # and the prices on its executions
            filled = _count(o.filledQuantity) or _filled(executions)[0]
            average = _filled(executions)[1]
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
            average if filled else None,
            submitted,
            payload,
            parent_id=parent_id,
            filled_at=executions[-1].time if executions else None,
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
        ports=frozenset({Port.BROKER, Port.MARKET_DATA}),
        asset_classes=frozenset({AssetClass.EQUITY, AssetClass.OPTION}),
        modes=frozenset({"paper", "live"}),
        auth_fields=(
            AuthField("host", "TWS or IB Gateway host", required=False, default=DEFAULT_HOST),
            AuthField(
                "port",
                "API port",
                required=False,
                kind="number",
                help="default 4002 for paper, 4001 for live (IB Gateway); TWS uses 7497 "
                "for paper, 7496 for live",
            ),
            AuthField(
                "client_id",
                "API client id",
                required=False,
                help="each running opentrader needs its own",
                kind="number",
                default=str(DEFAULT_CLIENT_ID),
            ),
            AuthField(
                "account_id",
                "Account id",
                required=False,
                help="such as DU1234567 (paper) or U1234567 (live); default: the first one",
            ),
        ),
        description="US stocks and options on an IBKR paper or live account, through TWS or "
        "IB Gateway running on this machine: positions, orders, quotes, bars and option "
        "chains (delayed 15 minutes without an IBKR market data subscription).",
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
