"""A small in-memory stand-in for ib_async's IB, for tests and offline demos.

It answers the calls the adapter makes with real ib_async objects (Trade, OrderStatus,
AccountValue, PortfolioItem). Market orders fill at the price; limit orders fill when
marketable and otherwise stay Submitted; sell stops fill once the price falls to the stop.
Orders sent with transmit=False wait for the order that transmits them, as TWS does with a
bracket: the legs stay PreSubmitted until the buy fills, and when one leg fills the other is
canceled. Resting orders are re-checked whenever trades are listed. Options are prices keyed
by OCC symbol and cost 100 times their price.

Like TWS, it reports a portfolio only for the account subscribed with reqAccountUpdates
(ib_async subscribes on connect only when the login manages a single account or `account=`
is passed), and lists only this client id's orders until reqAllOpenOrders fetches the open
orders of every client.

Market data: snapshots quote each price with a bid 0.05 below and an ask 0.05 above it, stamped
`now` (a fixed time for tests; the real time when None). With `live_data` off the login has no
subscription: a request for delayed data (type 3 or 4) gets delayed tickers, as IBKR sends
them, unless `delayed_data` is off too; anything else gets IBKR's "not subscribed" error.
`data_errors` makes IBKR answer a symbol's snapshots (or, under "history", every historical
request) with an error instead. Bars are whatever `history` holds for a symbol, and option
chains are the option symbols among the prices.
"""

from __future__ import annotations

import asyncio
import itertools
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from ib_async import (
    AccountValue,
    BarData,
    Contract,
    ContractDetails,
    Event,
    OptionChain,
    OrderStatus,
    PortfolioItem,
    Ticker,
    Trade,
    TradeLogEntry,
)
from ib_async.objects import OptionComputation

from opentrader.core import is_option_symbol, resolve_instrument

SPREAD = Decimal("0.05")
NOT_SUBSCRIBED = (354, "Requested market data is not subscribed.")
DELAYED_OFF = (
    10168,
    "Requested market data is not subscribed. Delayed market data is not enabled.",
)
DELAYED_NOTICE = (
    10167,
    "Requested market data is not subscribed. Displaying delayed market data.",
)
PACING = (
    162,
    "Historical Market Data Service error message:API historical data query cancelled: "
    "Historical data request pacing violation",
)


def _mult(symbol: str) -> int:
    return 100 if is_option_symbol(symbol) else 1


def _key(contract: Any) -> str:
    if contract.secType == "OPT":
        return (contract.localSymbol or "").replace(" ", "")
    return contract.symbol


class _Client:
    def __init__(self, ids: itertools.count) -> None:
        self._ids = ids

    def getReqId(self) -> int:  # noqa: N802 - ib_async's name
        return next(self._ids)


class FakeIB:
    def __init__(
        self,
        cash: Decimal = Decimal("100000"),
        accounts: tuple[str, ...] = ("DU1234567",),
        **prices: float,
    ) -> None:
        self.cash = cash
        self.accounts = list(accounts)
        self.prices = {s: Decimal(str(p)) for s, p in (prices or {"AAPL": 100}).items()}
        self.positions: dict[str, tuple[Decimal, Decimal]] = {}  # symbol -> (qty, avg/share)
        self.contracts: dict[str, Any] = {}
        self._trades: list[Trade] = []
        self._waiting: list[Trade] = []  # sent with transmit=False
        self.connected = False
        self.refuse = False  # connectAsync fails, as with TWS not running
        self.taken: set[int] = set()  # client ids another program is connected with
        self.connects = 0
        self.client_id = 0
        self._ids = itertools.count(1)
        self.client = _Client(self._ids)
        self._perm = itertools.count(900001)
        self.subscribed = ""  # the account reqAccountUpdates streams portfolio items for
        self._shared: set[int] = set()  # other clients' trades fetched by reqAllOpenOrders
        # market data
        self.errorEvent = Event("errorEvent")
        self.now: datetime | None = None  # when ticks arrive; None: the real time
        self.live_data = True  # the login has a market data subscription
        self.delayed_data = True  # delayed data is on (TWS's default)
        self.data_type = 1  # what reqMarketDataType last asked for
        self.data_errors: dict[str, tuple[int, str]] = {}  # symbol or "history" -> error
        self.history: dict[str, list[BarData]] = {}  # symbol -> its bars
        self.history_requests: list[dict[str, Any]] = []
        self.greeks: dict[str, tuple[float, float]] = {}  # option symbol -> (iv, delta)
        self.snapshots = 0

    # -- connection ----------------------------------------------------------------------
    async def connectAsync(  # noqa: N802
        self,
        host: str = "127.0.0.1",
        port: int = 7497,
        clientId: int = 1,
        timeout: float = 4,
        account: str = "",
    ) -> FakeIB:
        await asyncio.sleep(0)
        if self.refuse:
            raise ConnectionRefusedError(f"Connect call failed ('{host}', {port})")
        if clientId in self.taken:  # TWS hangs up and ib_async times out
            raise TimeoutError()
        self.connected, self.client_id, self.port = True, clientId, port
        self.connects += 1
        if not account and len(self.accounts) == 1:  # as ib_async's connectAsync does
            account = self.accounts[0]
        self.subscribed = account
        return self

    async def reqAccountUpdatesAsync(self, account: str) -> None:  # noqa: N802
        await asyncio.sleep(0)
        self.subscribed = account

    def isConnected(self) -> bool:  # noqa: N802
        return self.connected

    def disconnect(self) -> None:
        self.connected = False
        self.subscribed = ""
        self._shared.clear()

    def managedAccounts(self) -> list[str]:  # noqa: N802
        return list(self.accounts)

    # -- account -------------------------------------------------------------------------
    def _equity(self) -> Decimal:
        return self.cash + sum(
            (self.prices[s] * q * _mult(s) for s, (q, _) in self.positions.items()), Decimal(0)
        )

    def accountValues(self, account: str = "") -> list[AccountValue]:  # noqa: N802
        acct = account or self.accounts[0]
        rows = [
            ("NetLiquidation", self._equity()),
            ("TotalCashValue", self.cash),
            ("BuyingPower", self.cash - self._reserved()),
        ]
        out = [AccountValue(acct, tag, str(v), "USD", "") for tag, v in rows]
        out.append(AccountValue(acct, "NetLiquidation", "1", "BASE", ""))  # ignored
        return out

    def portfolio(self, account: str = "") -> list[PortfolioItem]:
        if not self.subscribed or (account and account != self.subscribed):
            return []
        out = []
        for symbol, (qty, avg) in sorted(self.positions.items()):
            price = self.prices[symbol]
            mult = _mult(symbol)
            out.append(
                PortfolioItem(
                    self.contracts[symbol],
                    float(qty),
                    float(price),
                    float(price * qty * mult),
                    float(avg * mult),  # IBKR's average cost is per contract for options
                    0.0,
                    0.0,
                    self.subscribed,
                )
            )
        return out

    # -- orders --------------------------------------------------------------------------
    async def qualifyContractsAsync(self, *contracts: Any) -> list[Any]:  # noqa: N802
        await asyncio.sleep(0)
        out: list[Any] = []
        for c in contracts:
            key = _key(c)
            if key not in self.prices:
                out.append(None)
                continue
            c.conId = abs(hash(key)) % 10**8
            if c.secType == "STK":
                c.primaryExchange = "NASDAQ"
            self.contracts[key] = c
            out.append(c)
        return out

    def trades(self) -> list[Trade]:
        self._work()
        return [
            t for t in self._trades if t.order.clientId == self.client_id or id(t) in self._shared
        ]

    async def reqAllOpenOrdersAsync(self) -> list[Trade]:  # noqa: N802
        await asyncio.sleep(0)
        self._work()
        fresh = [t for t in self._trades if t.orderStatus.status not in OrderStatus.DoneStates]
        self._shared.update(id(t) for t in fresh)
        return fresh

    def place_from_client(self, client_id: int, contract: Any, order: Any) -> Trade:
        """An order placed by another API client or by hand in TWS (client id 0)."""
        mine, self.client_id = self.client_id, client_id
        try:
            return self.placeOrder(contract, order)
        finally:
            self.client_id = mine

    def placeOrder(self, contract: Any, order: Any) -> Trade:  # noqa: N802
        order.orderId = order.orderId or next(self._ids)
        order.clientId = self.client_id
        status = OrderStatus(orderId=order.orderId, status="PendingSubmit")
        trade = Trade(contract, order, status, [], [TradeLogEntry(self._now(), "PendingSubmit")])
        self._trades.append(trade)
        self._waiting.append(trade)
        if order.transmit:
            batch, self._waiting = self._waiting, []
            for t in batch:
                t.order.permId = next(self._perm)
                self._accept(t)
        return trade

    def cancelOrder(self, order: Any) -> None:  # noqa: N802
        for t in self._trades:
            if t.order is order and t.orderStatus.status not in OrderStatus.DoneStates:
                self._set(t, "Cancelled")
                for child in self._children(t):
                    if child.orderStatus.status not in OrderStatus.DoneStates:
                        self._set(child, "Cancelled")

    # -- market data ---------------------------------------------------------------------
    def reqMarketDataType(self, marketDataType: int) -> None:  # noqa: N802
        self.data_type = marketDataType

    async def reqTickersAsync(  # noqa: N802
        self, *contracts: Any, regulatorySnapshot: bool = False
    ) -> list[Ticker]:
        await asyncio.sleep(0)
        out = []
        for c in contracts:
            ticker = Ticker(contract=c)
            out.append(ticker)
            req_id = next(self._ids)
            key = _key(c)
            problem = self.data_errors.get(key)
            if problem is None and not self.live_data:
                problem = NOT_SUBSCRIBED if self.data_type < 3 else None
                if self.data_type >= 3 and not self.delayed_data:
                    problem = DELAYED_OFF
            if problem is not None:
                self.errorEvent.emit(req_id, *problem, c)
                continue
            if not self.live_data:
                self.errorEvent.emit(req_id, *DELAYED_NOTICE, c)
            ticker.marketDataType = 1 if self.live_data else 3
            price = self.prices[key]
            ticker.bid, ticker.ask = float(price - SPREAD), float(price + SPREAD)
            ticker.last, ticker.volume = float(price), 1200.0
            ticker.time = self.now or datetime.now(UTC)
            if key in self.greeks:
                iv, delta = self.greeks[key]
                ticker.modelGreeks = OptionComputation(0, impliedVol=iv, delta=delta)
            self.snapshots += 1
        return out

    async def reqHistoricalDataAsync(  # noqa: N802
        self,
        contract: Any,
        endDateTime: Any,
        durationStr: str,
        barSizeSetting: str,
        whatToShow: str,
        useRTH: bool,
        formatDate: int = 1,
        keepUpToDate: bool = False,
        chartOptions: Any = (),
        timeout: float = 60,
    ) -> list[BarData]:
        await asyncio.sleep(0)
        self.history_requests.append(
            {
                "symbol": _key(contract),
                "end": endDateTime,
                "duration": durationStr,
                "bar_size": barSizeSetting,
                "what": whatToShow,
                "rth": useRTH,
            }
        )
        problem = self.data_errors.get("history")
        if problem is None and not self.live_data:  # IBKR serves no delayed history
            problem = (
                162,
                "Historical Market Data Service error message:No market data "
                "permissions for NASDAQ STK",
            )
        if problem is not None:
            self.errorEvent.emit(next(self._ids), *problem, contract)
            return []
        return list(self.history.get(_key(contract), []))

    def _options_of(self, underlying: str) -> list[Any]:
        out = []
        for symbol in sorted(self.prices):
            if not is_option_symbol(symbol):
                continue
            option = resolve_instrument(symbol).option
            if option is None or option.underlying != underlying:
                continue
            out.append(
                Contract(
                    secType="OPT",
                    conId=abs(hash(symbol)) % 10**8,
                    symbol=underlying,
                    lastTradeDateOrContractMonth=option.expiry.strftime("%Y%m%d"),
                    strike=float(option.strike),
                    right="C" if option.right.value == "call" else "P",
                    multiplier="100",
                    exchange="SMART",
                    currency="USD",
                    localSymbol=f"{underlying:<6}{symbol[len(underlying) :]}",
                    tradingClass=underlying,
                )
            )
        return out

    async def reqSecDefOptParamsAsync(  # noqa: N802
        self, underlyingSymbol: str, futFopExchange: str, underlyingSecType: str, conId: int
    ) -> list[OptionChain]:
        await asyncio.sleep(0)
        options = self._options_of(underlyingSymbol)
        if not options:
            return []
        expiries = sorted({c.lastTradeDateOrContractMonth for c in options})
        strikes = sorted({c.strike for c in options})
        return [OptionChain("SMART", conId, underlyingSymbol, "100", expiries, strikes)]

    async def reqContractDetailsAsync(self, contract: Any) -> list[ContractDetails]:  # noqa: N802
        await asyncio.sleep(0)
        return [
            ContractDetails(contract=c)
            for c in self._options_of(contract.symbol)
            if c.lastTradeDateOrContractMonth == contract.lastTradeDateOrContractMonth
        ]

    # -- simulation ----------------------------------------------------------------------
    @staticmethod
    def _now() -> datetime:
        return datetime.now(UTC)

    def _set(self, trade: Trade, status: str, message: str = "", code: int = 0) -> None:
        trade.orderStatus.status = status
        trade.log.append(TradeLogEntry(self._now(), status, message, code))

    def _children(self, trade: Trade) -> list[Trade]:
        return [
            t for t in self._trades if t.order.parentId and t.order.parentId == trade.order.orderId
        ]

    def _reserved(self) -> Decimal:
        return sum(
            (
                Decimal(str(t.order.lmtPrice))
                * Decimal(str(t.order.totalQuantity))
                * _mult(_key(t.contract))
                for t in self._trades
                if t.order.action == "BUY"
                and t.order.orderType == "LMT"
                and t.orderStatus.status in ("Submitted", "PreSubmitted")
            ),
            Decimal(0),
        )

    def _accept(self, trade: Trade) -> None:
        o = trade.order
        symbol = _key(trade.contract)
        qty = Decimal(str(o.totalQuantity))
        if o.parentId:
            parent = next((t for t in self._trades if t.order.orderId == o.parentId), None)
            filled = parent is not None and parent.orderStatus.status == "Filled"
            self._set(trade, "Submitted" if filled else "PreSubmitted")  # held until it fills
            return
        held = self.positions.get(symbol, (Decimal(0), Decimal(0)))[0]
        if o.action == "SELL" and qty > held:
            self._set(trade, "Inactive", "Order rejected - no shares to sell short", 201)
            return
        price = Decimal(str(o.lmtPrice)) if o.orderType == "LMT" else self.prices[symbol]
        if o.action == "BUY" and price * qty * _mult(symbol) > self.cash - self._reserved():
            self._set(trade, "Inactive", "Order rejected - insufficient funds", 201)
            return
        self._set(trade, "Submitted")
        self._try_fill(trade)

    def _try_fill(self, trade: Trade) -> None:
        o = trade.order
        symbol = _key(trade.contract)
        price = self.prices[symbol]
        if o.orderType == "STP":
            if price > Decimal(str(o.auxPrice)):
                return
        elif o.orderType == "LMT":
            limit = Decimal(str(o.lmtPrice))
            if not (price <= limit if o.action == "BUY" else price >= limit):
                return
            price = limit
        qty = Decimal(str(o.totalQuantity))
        held, avg = self.positions.get(symbol, (Decimal(0), Decimal(0)))
        change = qty if o.action == "BUY" else -qty
        self.cash -= change * price * _mult(symbol)
        new = held + change
        if not new:
            self.positions.pop(symbol, None)
        elif held == 0 or (held > 0) == (change > 0):
            self.positions[symbol] = (new, (abs(held) * avg + qty * price) / abs(new))
        else:
            self.positions[symbol] = (new, avg)
        trade.orderStatus.filled = float(qty)
        trade.orderStatus.remaining = 0.0
        trade.orderStatus.avgFillPrice = float(price)
        self._set(trade, "Filled")
        for child in self._children(trade):  # the buy filled: its legs go live
            if child.orderStatus.status == "PreSubmitted":
                self._set(child, "Submitted")
        if o.parentId:  # a leg filled: cancel the other one
            for t in self._trades:
                same_parent = t.order.parentId == o.parentId and t is not trade
                if same_parent and t.orderStatus.status not in OrderStatus.DoneStates:
                    self._set(t, "Cancelled")

    def _work(self) -> None:
        for t in list(self._trades):
            if t.orderStatus.status == "Submitted":
                self._try_fill(t)
