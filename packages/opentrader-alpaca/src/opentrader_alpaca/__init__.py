"""Alpaca for opentrader: one adapter serving the broker and market data ports.

Talks to Alpaca's REST APIs directly with httpx: the trading API for the account, positions
and orders, and the market data API for snapshots and bars. `alpaca:paper` (or any other
account name) uses the paper trading endpoint; `alpaca:live` uses the live one, with its own
keys, and its orders are blocked until `opentrader live enable alpaca:live`.

Options: contracts trade by OCC symbol as day orders, with no brackets. Chains and contract
quotes come from the options data API; the free plan's feed is "indicative" (delayed and
derived), the paid one "opra". Alpaca's own options approval level still applies on top of
opentrader's checks, and Alpaca, not opentrader, handles exercise and assignment. What it
did comes back as account activities (OPEXC, OPASN and OPEXP, with an OPTRD for the shares),
read by `settlements` into the filled orders a paper account books at expiry, so the journal
and results close the contract and open or close the shares.

Spreads (verticals and iron condors) go as one multi-leg order (`order_class` "mleg"): the
legs with their ratios and whether each opens or closes a position, at a net limit price
that is positive for a debit and negative for a credit, as Alpaca writes them. Alpaca needs
options level 3 for them, and it too refuses a short leg the order doesn't cover.

Crypto: US dollar pairs such as BTC/USD, as GTC market, limit or stop-limit orders around the
clock, from cash (Alpaca doesn't lend for crypto). Alpaca takes no plain stops and no
brackets for crypto, so a crypto stop arrives here as a stop-limit sell, and the order gate
places a crypto buy's stop-loss itself once the buy fills. Alpaca lists crypto positions as
BTCUSD; they are read back as BTC/USD. Quotes and bars come from the crypto data API, which
needs no paid plan.

Signing in: besides API keys, an account can be connected with Alpaca's OAuth ("Connect with
Alpaca" in Settings, or `opentrader connect alpaca:paper --oauth`), through the operator's
registered app (see `opentrader.connectors.oauth`). It asks for the `trading` and `data`
scopes and always names the env, paper unless it is a live ref; calls then carry
`Authorization: Bearer <token>`. Alpaca's tokens don't expire, so there is nothing to
refresh; a token Alpaca refuses (401) says to reconnect.
"""

from __future__ import annotations

import copy
import dataclasses
import logging
import time
from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from datetime import time as dtime
from decimal import Decimal, InvalidOperation
from typing import Any, Literal
from urllib.parse import quote, urlencode
from zoneinfo import ZoneInfo

import httpx

from opentrader.connectors import AuthField, ConnectorDescriptor, Mode, ValidationResult
from opentrader.core import (
    Account,
    ApprovedOrder,
    AssetClass,
    Bar,
    Instrument,
    NewsItem,
    OptionDetails,
    OptionLeg,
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
    crypto_pair,
    parse_occ,
)
from opentrader.core.options import multiplier

log = logging.getLogger(__name__)
NEW_YORK = ZoneInfo("America/New_York")

PAPER_URL = "https://paper-api.alpaca.markets"
LIVE_URL = "https://api.alpaca.markets"
OPTION_FEEDS = {"iex": "indicative", "sip": "opra"}  # the options feed each stock plan gets
DATA_URL = "https://data.alpaca.markets"
AUTHORIZE_URL = "https://app.alpaca.markets/oauth/authorize"
TOKEN_URL = "https://api.alpaca.markets/oauth/token"  # for paper and live tokens alike
SCOPES = "trading data"  # reading the account needs no scope; no account:write
CRYPTO_DATA = "/v1beta3/crypto/us"
ORDER_PAGE = 500  # the most orders Alpaca lists per request
SETTLEMENT_DAYS = 10  # how far back `settlements` reads exercises, assignments and expiries
SETTLEMENT_EVERY = 300.0  # seconds between reads of them: they change only after a close
# An activity type, and the journal event, order source and verb paper uses for it
SETTLEMENTS = {
    "OPEXC": ("option_exercise", "exercise", "exercised"),
    "OPASN": ("option_assignment", "assignment", "assigned"),
    "OPEXP": ("option_expired", "expiry", "expired"),
}

TIMEFRAMES = {
    Timeframe.M1: "1Min",
    Timeframe.M5: "5Min",
    Timeframe.M15: "15Min",
    Timeframe.H1: "1Hour",
    Timeframe.D1: "1Day",
    Timeframe.W1: "1Week",
}

# Alpaca has many order states; opentrader keeps the few the gate and journal reason about.
STATUSES = {
    "new": OrderStatus.OPEN,
    "accepted": OrderStatus.OPEN,
    "held": OrderStatus.OPEN,
    "calculated": OrderStatus.OPEN,
    "done_for_day": OrderStatus.OPEN,
    "pending_replace": OrderStatus.OPEN,
    "pending_cancel": OrderStatus.OPEN,
    "stopped": OrderStatus.OPEN,
    "suspended": OrderStatus.OPEN,
    "accepted_for_bidding": OrderStatus.OPEN,
    "pending_new": OrderStatus.PENDING,
    "partially_filled": OrderStatus.PARTIALLY_FILLED,
    "filled": OrderStatus.FILLED,
    "canceled": OrderStatus.CANCELED,
    "replaced": OrderStatus.CANCELED,
    "expired": OrderStatus.EXPIRED,
    "rejected": OrderStatus.REJECTED,
}


class AlpacaError(Exception):
    def __init__(self, status: int, message: str) -> None:
        self.status = status
        super().__init__(f"Alpaca {status}: {message}")


class AlpacaNotFound(AlpacaError, LookupError):
    pass


class AlpacaAuthError(AlpacaError, PermissionError):
    pass


def _plain(value: Decimal) -> str:
    """190 for 190.00, 2.5 for 2.50: a number as a person writes it."""
    return format(value.normalize(), "f")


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
    return d if d is not None and d > 0 else None  # Alpaca sends 0 for "no quote"


def _occ(symbol: str) -> OptionDetails:
    """Parse an OCC option symbol such as AAPL240119C00190000."""
    return parse_occ(symbol)


def _when(value: str | None) -> datetime | None:
    if not value:
        return None
    # Alpaca sends RFC 3339 with up to nanoseconds; Python parses microseconds.
    text = value.replace("Z", "+00:00")
    head, dot, rest = text.partition(".")
    if dot:
        n = len(rest) - len(rest.lstrip("0123456789"))
        digits, tz = rest[:n], rest[n:]
        text = f"{head}.{digits[:6]}{tz}"
    return datetime.fromisoformat(text)


def _rfc3339(when: datetime) -> str:
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return when.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _qty(value: Decimal) -> str:
    return format(value.normalize(), "f")


class AlpacaAdapter:
    mode: Literal["paper", "live"] = "paper"
    supports_spreads = True  # as multi-leg ("mleg") orders

    def __init__(
        self,
        key_id: str = "",
        secret_key: str = "",
        *,
        oauth_token: str | None = None,
        account_label: str = "paper",
        feed: str = "iex",
        trading_url: str = PAPER_URL,
        data_url: str = DATA_URL,
        transport: httpx.BaseTransport | None = None,
        timeout: float = 15.0,
        mode: Literal["paper", "live"] = "paper",
    ) -> None:
        self.mode = mode
        self.oauth = bool(oauth_token)
        if oauth_token:
            headers = {"Authorization": f"Bearer {oauth_token}"}
        else:
            headers = {"APCA-API-KEY-ID": key_id, "APCA-API-SECRET-KEY": secret_key}
        self._trading = httpx.Client(
            base_url=trading_url, headers=headers, transport=transport, timeout=timeout
        )
        self._data = httpx.Client(
            base_url=data_url, headers=headers, transport=transport, timeout=timeout
        )
        self.account_ref = f"alpaca:{account_label}"
        self.feed = feed
        self.adjustment = "raw"  # live prices as traded; backtests ask for split_adjusted()
        self._settled: tuple[float, list[Order]] | None = None  # when read, and what

    def split_adjusted(self) -> AlpacaAdapter:
        """This connection with stock bars adjusted for splits, for backtests: raw history
        reads a split as a crash."""
        adjusted = copy.copy(self)
        adjusted.adjustment = "split"
        return adjusted

    # -- HTTP --------------------------------------------------------------------------
    def _request(self, client: httpx.Client, method: str, path: str, **kw: Any) -> Any:
        resp = client.request(method, path, **kw)
        if resp.status_code >= 400:
            try:
                message = resp.json().get("message", resp.text)
            except ValueError:
                message = resp.text
            if resp.status_code == 401 and self.oauth:
                raise AlpacaAuthError(
                    401,
                    f"Alpaca no longer accepts the sign-in for {self.account_ref}; reconnect "
                    "Alpaca (Settings, Connect with Alpaca, or `opentrader connect "
                    f"{self.account_ref} --oauth`)",
                )
            if resp.status_code in (401, 403):
                raise AlpacaAuthError(resp.status_code, message)
            if resp.status_code == 404:
                raise AlpacaNotFound(resp.status_code, message)
            raise AlpacaError(resp.status_code, message)
        if resp.status_code == 204 or not resp.content:
            return None
        return resp.json()

    # -- BrokerPort --------------------------------------------------------------------
    def account(self) -> Account:
        a = self._request(self._trading, "GET", "/v2/account")
        return Account(
            self.account_ref,
            a.get("currency", "USD"),
            _dec(a.get("cash")) or Decimal(0),
            _dec(a.get("equity")) or Decimal(0),
            _dec(a.get("buying_power")) or Decimal(0),
            account_number=a.get("account_number") or None,
            last_close_equity=_dec(a.get("last_equity")),  # as of the last close, 4pm New York
        )

    def positions(self) -> list[Position]:
        out = []
        for p in self._request(self._trading, "GET", "/v2/positions"):
            try:
                instrument = self._instrument(p)
            except ValueError as exc:
                log.warning("skipping Alpaca position %s: %s", p.get("symbol"), exc)
                continue
            qty = _dec(p.get("qty")) or Decimal(0)
            if p.get("side") == "short" and qty > 0:
                qty = -qty
            out.append(
                Position(
                    self.account_ref,
                    instrument,
                    qty,
                    _dec(p.get("avg_entry_price")) or Decimal(0),
                    _dec(p.get("market_value")),
                )
            )
        return out

    def orders(self, status: OrderStatus | None = None) -> list[Order]:
        # Always "all": a bracket's legs stay open after the buy itself has filled, and with
        # Alpaca's "open" filter they would go missing along with their filled parent.
        params = {"status": "all", "limit": ORDER_PAGE, "direction": "desc", "nested": "true"}
        rows = self._request(self._trading, "GET", "/v2/orders", params=params)
        if len(rows) >= ORDER_PAGE:
            # A full page: older orders that are still working (a GTC limit, say) may be past
            # it, so fetch the open ones too and add those not listed yet.
            seen = {row.get("id") for row in rows}
            params["status"] = "open"
            opened = self._request(self._trading, "GET", "/v2/orders", params=params)
            rows = rows + [row for row in opened if row.get("id") not in seen]
        orders = []
        for row in rows:
            items = [(row, None)]
            if row.get("order_class") != "mleg":  # a spread's legs are part of it, not orders
                items += [(leg, row.get("id")) for leg in row.get("legs") or []]
            for item, parent_id in items:
                # One order this connector cannot describe (placed from Alpaca's own app, say)
                # must not break the listing, which every proposal reads.
                try:
                    order = self._order(item)
                except (KeyError, ValueError, ArithmeticError) as exc:
                    log.warning("skipping Alpaca order %s: %s", item.get("id"), exc)
                    continue
                if parent_id is not None:
                    order = dataclasses.replace(order, parent_id=parent_id)
                orders.append(order)
        return [o for o in orders if status is None or o.status is status]

    def submit(self, order: ApprovedOrder) -> Order:
        if not isinstance(order, ApprovedOrder):
            raise TypeError("AlpacaAdapter.submit needs an ApprovedOrder from the governance layer")
        intent = order.intent
        asset = intent.instrument.asset_class
        if asset not in (AssetClass.EQUITY, AssetClass.OPTION, AssetClass.CRYPTO):
            raise ValueError("the Alpaca connector trades US stocks, options and crypto only")
        if asset is not AssetClass.EQUITY and intent.bracketed:
            raise ValueError(f"Alpaca takes no stop-loss or take-profit on {asset.value}")
        if asset is AssetClass.CRYPTO and intent.order_type is OrderType.STOP:
            raise ValueError("Alpaca takes crypto stops as stop-limit orders only")
        client_id = order.client_id
        if intent.legs:
            return self._submit_spread(intent, client_id)
        body: dict[str, Any] = {
            "symbol": intent.instrument.symbol,
            "qty": _qty(intent.quantity),
            "side": intent.side.value,
            "type": intent.order_type.value,
            "time_in_force": intent.time_in_force.value,
            "client_order_id": client_id,
        }
        if intent.instrument.option is not None:
            body["time_in_force"] = "day"  # the only time in force Alpaca takes for options
        elif asset is AssetClass.CRYPTO and intent.time_in_force is not TimeInForce.IOC:
            body["time_in_force"] = "gtc"  # crypto takes gtc or ioc
        if intent.limit_price is not None:
            body["limit_price"] = str(intent.limit_price)
        if intent.stop_price is not None:
            body["stop_price"] = str(intent.stop_price)
        if intent.bracketed:
            # Alpaca places the legs once the buy fills: "bracket" for both, "oto" for one.
            both = intent.stop_loss is not None and intent.take_profit is not None
            body["order_class"] = "bracket" if both else "oto"
            if intent.take_profit is not None:
                body["take_profit"] = {"limit_price": str(intent.take_profit)}
            if intent.stop_loss is not None:
                body["stop_loss"] = {"stop_price": str(intent.stop_loss)}
        try:
            row = self._request(self._trading, "POST", "/v2/orders", json=body)
        except AlpacaError as exc:
            if exc.status not in (403, 422):
                raise
            # Alpaca refuses orders it will not accept (buying power, bad qty) with 403/422;
            # report them as rejected orders, the same way the paper broker does.
            return Order(
                client_id,
                intent,
                OrderStatus.REJECTED,
                submitted_at=datetime.now(UTC),
                broker_payload={"reason": str(exc)},
            )
        return self._order(row, intent)

    def _submit_spread(self, intent: OrderIntent, client_id: str) -> Order:
        """A spread as one multi-leg order. Each leg says whether it opens or closes, from
        the positions held now."""
        held = {p.instrument.symbol: p.quantity for p in self.positions()}
        legs = []
        for leg in intent.legs:
            have = held.get(leg.instrument.symbol, Decimal(0))
            if leg.side is Side.BUY:
                position_intent = "buy_to_close" if have < 0 else "buy_to_open"
            else:
                position_intent = "sell_to_close" if have > 0 else "sell_to_open"
            legs.append(
                {
                    "symbol": leg.instrument.symbol,
                    "ratio_qty": str(leg.ratio),
                    "side": leg.side.value,
                    "position_intent": position_intent,
                }
            )
        assert intent.limit_price is not None  # a spread intent always has one
        net = intent.limit_price if intent.side is Side.BUY else -intent.limit_price
        body: dict[str, Any] = {
            "order_class": "mleg",
            "qty": _qty(intent.quantity),
            "type": "limit",
            "limit_price": str(net),  # Alpaca: positive is a debit, negative a credit
            "time_in_force": "day",
            "client_order_id": client_id,
            "legs": legs,
        }
        try:
            row = self._request(self._trading, "POST", "/v2/orders", json=body)
        except AlpacaError as exc:
            if exc.status not in (403, 422):
                raise
            return Order(
                client_id,
                intent,
                OrderStatus.REJECTED,
                submitted_at=datetime.now(UTC),
                broker_payload={"reason": str(exc)},
            )
        return self._order(row, intent)

    def settlements(self) -> list[Order]:
        """Exercises, assignments and expiries of the last SETTLEMENT_DAYS, as the filled
        orders a paper account books for them (see `opentrader.builtin.paper`): the contract
        closed at nothing, with an `option_event` saying what happened, and the shares
        bought or sold at the strike. Both name the contract in `broker_payload["contract"]`,
        for the gate to link them to the order that opened it. Read at most every
        SETTLEMENT_EVERY seconds."""
        now = time.monotonic()
        if self._settled is not None and now - self._settled[0] < SETTLEMENT_EVERY:
            return self._settled[1]
        after = (datetime.now(UTC) - timedelta(days=SETTLEMENT_DAYS)).date().isoformat()
        params = {
            "activity_types": ",".join([*SETTLEMENTS, "OPTRD"]),
            "after": after,
            "direction": "desc",
            "page_size": 100,
        }
        rows = self._request(self._trading, "GET", "/v2/account/activities", params=params)
        trades = [r for r in rows or [] if r.get("activity_type") == "OPTRD"]
        out: list[Order] = []
        for row in rows or []:
            if row.get("activity_type") not in SETTLEMENTS:
                continue
            try:
                out += self._settlement(row, trades)
            except (KeyError, ValueError, ArithmeticError) as exc:
                log.warning("skipping Alpaca activity %s: %s", row.get("id"), exc)
        self._settled = (now, out)
        return out

    def _settlement(self, row: Mapping[str, Any], trades: list[Mapping[str, Any]]) -> list[Order]:
        kind, source, verb = SETTLEMENTS[row["activity_type"]]
        contract = self._instrument({"symbol": row["symbol"], "asset_class": "us_option"})
        option = contract.option
        assert option is not None
        qty = Decimal(str(row["qty"]))  # what left the account: negative for a long contract
        n, long = abs(qty), qty < 0
        shares_row = None
        if kind != "option_expired":  # the shares that moved, by id, else by day and size
            size = n * multiplier(contract)
            shares_row = next((r for r in trades if r.get("id") == row.get("id")), None) or next(
                (
                    r
                    for r in trades
                    if r.get("symbol") == option.underlying
                    and r.get("date") == row.get("date")
                    and abs(Decimal(str(r.get("qty") or 0))) == size
                ),
                None,
            )
        day = date.fromisoformat(str(row["date"])[:10])
        when = datetime.combine(day, dtime(16), NEW_YORK)  # Alpaca says the day only
        activity = str(row["id"])
        strike = _plain(option.strike)
        name = f"{option.underlying} {strike} {option.right.value}"
        name = f"{_plain(n)} {name}s" if n != 1 else name
        orders: list[Order] = []
        shares, cash, stock_id = Decimal(0), Decimal(0), None
        if shares_row is not None:
            shares = Decimal(str(shares_row["qty"]))
            price = Decimal(str(shares_row.get("price") or option.strike))
            cash = _dec(shares_row.get("net_amount")) or -shares * price
            stock_id = f"alpaca-act-{activity}-shares"
            stock = OrderIntent(
                self.account_ref,
                Instrument(option.underlying),
                Side.BUY if shares > 0 else Side.SELL,
                abs(shares),
                rationale=f"{option.expiry.date()} expiry: {name} {verb}",
                source=source,
            )
            orders.append(
                Order(
                    stock_id,
                    stock,
                    OrderStatus.FILLED,
                    abs(shares),
                    price,
                    when,
                    {"contract": contract.symbol},
                    filled_at=when,
                )
            )
            did = "bought" if shares > 0 else ("sold" if long else "delivered")
            message = f"{name} {verb}: {did} {_plain(abs(shares))} {option.underlying} at {strike}"
            settled = "shares"
        elif kind == "option_expired":
            message, settled = f"{name} expired worthless", "worthless"
        else:
            message, settled = f"{name} {verb}, settled in cash", "cash"
            cash = _dec(row.get("net_amount")) or Decimal(0)
        close = OrderIntent(
            self.account_ref,
            contract,
            Side.SELL if long else Side.BUY,
            n,
            rationale=f"{option.expiry.date()} expiry: {message}",
            source=source,
        )
        event = {
            "kind": kind,
            "symbol": contract.symbol,
            "underlying": option.underlying,
            "right": option.right.value,
            "strike": str(option.strike),
            "expiry": option.expiry.date().isoformat(),
            "position": "long" if long else "short",
            "quantity": str(n),
            "shares": str(shares),
            "settled": settled,
            "cash": str(cash),
            "stock_order_id": stock_id,
            "message": message,
        }
        orders.append(
            Order(
                f"alpaca-act-{activity}",
                close,
                OrderStatus.FILLED,
                n,
                Decimal(0),
                when,
                {"contract": contract.symbol, "option_event": event},
                filled_at=when,
            )
        )
        return orders

    def order(self, order_id: str) -> Order | None:
        try:
            row = self._request(self._trading, "GET", f"/v2/orders/{order_id}")
        except AlpacaError as exc:
            if exc.status in (404, 422):  # 422: not an id Alpaca knows the shape of
                return None
            raise
        return self._order(row)

    def find(self, client_id: str) -> Order | None:
        try:
            row = self._request(
                self._trading,
                "GET",
                "/v2/orders:by_client_order_id",
                params={"client_order_id": client_id},
            )
        except AlpacaNotFound:
            return None
        return self._order(row)

    def cancel(self, order_id: str) -> Order:
        try:
            self._request(self._trading, "DELETE", f"/v2/orders/{order_id}")
        except AlpacaNotFound:
            raise
        except AlpacaError as exc:
            if exc.status != 422:  # 422: not cancelable (already closed) or a malformed id
                raise
        try:
            row = self._request(self._trading, "GET", f"/v2/orders/{order_id}")
        except AlpacaError as exc:
            if exc.status in (404, 422):
                raise AlpacaNotFound(exc.status, f"no Alpaca order {order_id!r}") from None
            raise
        return self._order(row)

    # -- MarketDataPort ----------------------------------------------------------------
    def quote(self, instrument: Instrument) -> Quote:
        symbol = instrument.symbol
        if instrument.option is not None:
            return self._option_quote(instrument)
        if instrument.asset_class is AssetClass.CRYPTO:
            return self._crypto_quote(instrument)
        try:
            snap = self._request(
                self._data, "GET", f"/v2/stocks/{symbol}/snapshot", params={"feed": self.feed}
            )
        except AlpacaError as exc:
            if exc.status in (400, 404, 422):
                raise LookupError(f"no Alpaca data for {symbol}: {exc}") from None
            raise
        q = (snap or {}).get("latestQuote") or {}
        t = (snap or {}).get("latestTrade") or {}
        bid, ask, last = _price(q.get("bp")), _price(q.get("ap")), _price(t.get("p"))
        if bid is None and ask is None and last is None:
            raise LookupError(f"no price for {symbol} from Alpaca")
        ts = _when(t.get("t")) or _when(q.get("t")) or datetime.now(UTC)
        return Quote(instrument, bid=bid, ask=ask, last=last, ts=ts)

    def bars(
        self, instrument: Instrument, timeframe: Timeframe, start: datetime, end: datetime
    ) -> list[Bar]:
        crypto = instrument.asset_class is AssetClass.CRYPTO
        path = f"{CRYPTO_DATA}/bars" if crypto else f"/v2/stocks/{instrument.symbol}/bars"
        params: dict[str, Any] = {
            "timeframe": TIMEFRAMES[timeframe],
            "start": _rfc3339(start),
            "end": _rfc3339(end),
            "limit": 10000,
        }
        if crypto:
            params["symbols"] = instrument.symbol
        else:
            params.update(adjustment=self.adjustment, feed=self.feed)
        bars: list[Bar] = []
        while True:
            try:
                page = self._request(self._data, "GET", path, params=params)
            except AlpacaError as exc:
                if exc.status in (400, 404, 422):
                    raise LookupError(f"no Alpaca bars for {instrument.symbol}: {exc}") from None
                raise
            rows = page.get("bars") or []
            if crypto:  # keyed by symbol, as the crypto API serves several at once
                rows = rows.get(instrument.symbol) or [] if isinstance(rows, dict) else []
            for b in rows:
                o, h, low, c = (_dec(b.get(k)) for k in ("o", "h", "l", "c"))
                ts = _when(b.get("t"))
                if ts is None or o is None or h is None or low is None or c is None:
                    continue
                bars.append(
                    Bar(instrument, timeframe, ts, o, h, low, c, _dec(b.get("v")) or Decimal(0))
                )
            token = page.get("next_page_token")
            if not token:
                return sorted(bars, key=lambda bar: bar.ts)
            params["page_token"] = token

    def news(self, symbols: list[str], since: datetime) -> list[NewsItem]:
        """Headlines about `symbols` since `since` from Alpaca's news API (Benzinga's wire),
        oldest first. Free with any Alpaca account; at most 200 a call."""
        params: dict[str, Any] = {
            "symbols": ",".join(symbols),
            "start": _rfc3339(since),
            "sort": "asc",
            "limit": 50,
            "include_content": "false",
        }
        items: list[NewsItem] = []
        while len(items) < 200:
            page = self._request(self._data, "GET", "/v1beta1/news", params=params) or {}
            for row in page.get("news") or []:
                when = _when(row.get("created_at"))
                if when is None or not row.get("headline"):
                    continue
                items.append(
                    NewsItem(
                        f"alpaca-{row.get('id')}",
                        str(row["headline"]),
                        when,
                        tuple(str(s).upper() for s in row.get("symbols") or ()),
                        str(row.get("summary") or ""),
                        str(row.get("url") or ""),
                        str(row.get("source") or "Alpaca news").capitalize(),
                    )
                )
            token = page.get("next_page_token")
            if not token:
                break
            params["page_token"] = token
        return items

    def _crypto_quote(self, instrument: Instrument) -> Quote:
        symbol = instrument.symbol
        try:
            page = self._request(
                self._data, "GET", f"{CRYPTO_DATA}/snapshots", params={"symbols": symbol}
            )
        except AlpacaError as exc:
            if exc.status in (400, 404, 422):
                raise LookupError(f"no Alpaca data for {symbol}: {exc}") from None
            raise
        snap = ((page or {}).get("snapshots") or {}).get(symbol) or {}
        q = snap.get("latestQuote") or {}
        t = snap.get("latestTrade") or {}
        bid, ask, last = _price(q.get("bp")), _price(q.get("ap")), _price(t.get("p"))
        if bid is None and ask is None and last is None:
            raise LookupError(f"no price for {symbol} from Alpaca")
        ts = _when(q.get("t")) or _when(t.get("t")) or datetime.now(UTC)
        return Quote(instrument, bid=bid, ask=ask, last=last, ts=ts)

    # -- options -----------------------------------------------------------------------
    @property
    def options_feed(self) -> str:
        return OPTION_FEEDS.get(self.feed, "indicative")

    def option_expirations(self, underlying: str) -> list[date]:
        today = datetime.now(UTC).date()
        params: dict[str, Any] = {
            "underlying_symbols": underlying,
            "status": "active",
            # Without dates Alpaca lists only this week's contracts.
            "expiration_date_gte": today.isoformat(),
            "expiration_date_lte": (today + timedelta(days=3 * 366)).isoformat(),
            "limit": 10000,
        }
        dates: set[date] = set()
        for _ in range(50):  # pages; a big chain is a few thousand contracts
            page = self._request(self._trading, "GET", "/v2/options/contracts", params=params)
            for c in page.get("option_contracts") or []:
                try:
                    dates.add(date.fromisoformat(c["expiration_date"]))
                except (KeyError, TypeError, ValueError):
                    continue
            token = page.get("next_page_token")
            if not token:
                break
            params["page_token"] = token
        return sorted(dates)

    def option_chain(self, underlying: str, expiry: date) -> list[OptionQuote]:
        params: dict[str, Any] = {
            "feed": self.options_feed,
            "expiration_date": expiry.isoformat(),
            "limit": 1000,
        }
        out: list[OptionQuote] = []
        for _ in range(20):
            try:
                page = self._request(
                    self._data, "GET", f"/v1beta1/options/snapshots/{underlying}", params=params
                )
            except AlpacaError as exc:
                if exc.status in (400, 404, 422):
                    raise LookupError(f"no Alpaca options for {underlying}: {exc}") from None
                raise
            for symbol, snap in (page.get("snapshots") or {}).items():
                try:
                    out.append(self._option_snapshot(symbol, snap or {}))
                except ValueError:
                    continue
            token = page.get("next_page_token")
            if not token:
                break
            params["page_token"] = token
        return sorted(out, key=lambda q: q.instrument.symbol)

    def _option_quote(self, instrument: Instrument) -> Quote:
        try:
            page = self._request(
                self._data,
                "GET",
                "/v1beta1/options/snapshots",
                params={"symbols": instrument.symbol, "feed": self.options_feed},
            )
        except AlpacaError as exc:
            if exc.status in (400, 404, 422):
                raise LookupError(f"no Alpaca data for {instrument.symbol}: {exc}") from None
            raise
        snap = (page.get("snapshots") or {}).get(instrument.symbol)
        if not snap:
            raise LookupError(f"no price for {instrument.symbol} from Alpaca")
        q = self._option_snapshot(instrument.symbol, snap)
        if q.bid is None and q.ask is None and q.last is None:
            raise LookupError(f"no price for {instrument.symbol} from Alpaca")
        return Quote(instrument, q.bid, q.ask, q.last, q.ts or datetime.now(UTC))

    @staticmethod
    def _option_snapshot(symbol: str, snap: Mapping[str, Any]) -> OptionQuote:
        q = snap.get("latestQuote") or {}
        t = snap.get("latestTrade") or {}
        greeks = snap.get("greeks") or {}
        daily = snap.get("dailyBar") or {}
        volume = _dec(daily.get("v"))
        return OptionQuote(
            Instrument(symbol, AssetClass.OPTION, option=_occ(symbol)),
            bid=_price(q.get("bp")),
            ask=_price(q.get("ap")),
            last=_price(t.get("p")),
            volume=int(volume) if volume is not None else None,
            implied_volatility=_dec(snap.get("impliedVolatility")),
            delta=_dec(greeks.get("delta")),
            ts=_when(q.get("t")) or _when(t.get("t")),
        )

    # -- mapping -----------------------------------------------------------------------
    @staticmethod
    def _instrument(row: Mapping[str, Any]) -> Instrument:
        asset, symbol = row.get("asset_class", "us_equity"), row["symbol"]
        if asset == "us_equity":
            return Instrument(symbol, AssetClass.EQUITY)
        if asset == "crypto":
            # Orders say BTC/USD, positions BTCUSD. Only US dollar pairs are read.
            if "/" not in symbol and symbol.endswith("USD"):
                symbol = f"{symbol[:-3]}/USD"
            return Instrument(crypto_pair(symbol), AssetClass.CRYPTO)
        if asset == "us_option":
            return Instrument(symbol, AssetClass.OPTION, option=_occ(symbol))
        raise ValueError(f"unknown Alpaca asset class {asset!r}")

    def _order(self, row: Mapping[str, Any], intent: OrderIntent | None = None) -> Order:
        alpaca_type = row.get("type") or row.get("order_type") or "market"
        payload = {
            "alpaca_status": row.get("status"),
            "client_order_id": row.get("client_order_id"),
            "alpaca_type": alpaca_type,
            "alpaca_time_in_force": row.get("time_in_force"),
        }
        if row.get("notional"):
            payload["notional"] = row["notional"]
        if row.get("order_class") == "mleg":
            return self._spread_order(row, payload, intent)
        if intent is None:
            intent = self._intent_from(row, alpaca_type)
        return Order(
            row["id"],
            intent,
            STATUSES.get(row.get("status", ""), OrderStatus.OPEN),
            _dec(row.get("filled_qty")) or Decimal(0),
            _dec(row.get("filled_avg_price")),
            _when(row.get("submitted_at")),
            payload,
            filled_at=_when(row.get("filled_at")),
        )

    def _spread_order(
        self, row: Mapping[str, Any], payload: dict[str, Any], intent: OrderIntent | None
    ) -> Order:
        """A multi-leg order: one order for the spread, with each leg's fill price."""
        rows = list(row.get("legs") or [])
        if intent is None:
            legs = tuple(
                OptionLeg(
                    self._instrument({**leg, "asset_class": "us_option"}),
                    Side(leg["side"]),
                    int(_dec(leg.get("ratio_qty")) or 1),
                )
                for leg in rows
            )
            net = _dec(row.get("limit_price"))
            if net is None or not legs:
                raise ValueError("a multi-leg order with no net limit price or no legs")
            intent = OrderIntent(
                self.account_ref,
                legs[0].instrument,
                Side.BUY if net > 0 else Side.SELL,
                _dec(row.get("qty")) or Decimal(0),
                OrderType.LIMIT,
                limit_price=abs(net),
                time_in_force=TimeInForce.DAY,
                source="broker",
                legs=legs,
            )
        by_symbol = {leg.get("symbol"): leg for leg in rows}
        prices = [
            _price((by_symbol.get(leg.instrument.symbol) or {}).get("filled_avg_price"))
            for leg in intent.legs
        ]
        known = [p for p in prices if p is not None]
        avg = _dec(row.get("filled_avg_price"))
        return Order(
            row["id"],
            intent,
            STATUSES.get(row.get("status", ""), OrderStatus.OPEN),
            _dec(row.get("filled_qty")) or Decimal(0),
            abs(avg) if avg is not None else None,  # Alpaca signs a credit negative
            _when(row.get("submitted_at")),
            payload,
            leg_prices=tuple(known) if len(known) == len(prices) else (),
            filled_at=_when(row.get("filled_at")),
        )

    def _intent_from(self, row: Mapping[str, Any], alpaca_type: str) -> OrderIntent:
        """Describe an Alpaca order in core terms, as closely as the core types allow."""
        instrument = self._instrument(row)
        limit, stop = _dec(row.get("limit_price")), _dec(row.get("stop_price"))
        try:
            kind = OrderType(alpaca_type)
        except ValueError:  # trailing_stop: its current stop level is in stop_price
            kind = OrderType.STOP if "stop" in alpaca_type else OrderType.MARKET
        if kind is OrderType.STOP_LIMIT and (limit is None or stop is None):
            kind = OrderType.LIMIT if limit is not None else OrderType.STOP
        if kind is OrderType.LIMIT and limit is None:
            kind = OrderType.MARKET
        if kind is OrderType.STOP and stop is None:
            kind = OrderType.MARKET
        try:
            tif = TimeInForce(row.get("time_in_force", "day"))
        except ValueError:  # opg and cls; the raw value stays in the payload
            tif = TimeInForce.DAY
        stop_loss = take_profit = None
        bracket_entry = row["side"] == "buy" and kind in (OrderType.MARKET, OrderType.LIMIT)
        if bracket_entry and row.get("order_class") in ("bracket", "oto"):
            for leg in row.get("legs") or []:
                if leg.get("type") == "limit":
                    take_profit = _price(leg.get("limit_price"))
                elif "stop" in (leg.get("type") or ""):
                    stop_loss = _price(leg.get("stop_price"))
            if stop_loss is not None and take_profit is not None and stop_loss >= take_profit:
                stop_loss = take_profit = None  # not a shape opentrader can describe
        return OrderIntent(
            self.account_ref,
            instrument,
            Side(row["side"]),
            self._quantity(row, instrument, limit),
            kind,
            limit_price=limit if kind in (OrderType.LIMIT, OrderType.STOP_LIMIT) else None,
            stop_price=stop if kind in (OrderType.STOP, OrderType.STOP_LIMIT) else None,
            time_in_force=tif,
            source="broker",
            stop_loss=stop_loss,
            take_profit=take_profit,
        )

    def _quantity(
        self, row: Mapping[str, Any], instrument: Instrument, limit: Decimal | None
    ) -> Decimal:
        """Shares ordered. A dollar-notional order has no qty until it fills, so estimate it."""
        qty = _dec(row.get("qty"))
        if qty:
            return qty
        filled = _dec(row.get("filled_qty"))
        notional = _dec(row.get("notional"))
        if not notional:
            if filled:
                return filled
            raise ValueError("the order has neither a quantity nor a notional amount")
        price = limit or _dec(row.get("filled_avg_price"))
        if not price:
            try:
                q = self.quote(instrument)
                price = q.ask or q.last or q.bid
            except Exception:
                price = None
        if not price:
            raise ValueError(f"cannot size a ${notional} order without a price")
        return max(notional / price, filled or Decimal(0))

    def close(self) -> None:
        self._trading.close()
        self._data.close()


class AlpacaConnector:
    descriptor = ConnectorDescriptor(
        id="alpaca",
        title="Alpaca",
        ports=frozenset({Port.BROKER, Port.MARKET_DATA}),
        asset_classes=frozenset({AssetClass.EQUITY, AssetClass.OPTION, AssetClass.CRYPTO}),
        modes=frozenset({"paper", "live"}),  # live: alpaca:live, then `opentrader live enable`
        auth_fields=(
            AuthField("key_id", "API key ID", env=("APCA_API_KEY_ID",)),
            AuthField("secret_key", "API secret key", secret=True, env=("APCA_API_SECRET_KEY",)),
            AuthField(
                "feed",
                "Market data feed",
                required=False,
                help="iex is free; sip needs a paid plan",
                kind="choice",
                choices=("iex", "sip"),
                default="iex",
            ),
        ),
        description="US stocks, options and crypto: paper or live account, positions, orders, "
        "quotes, bars and option chains.",
        docs_url="https://docs.alpaca.markets/",
        oauth=True,  # Connect with Alpaca, through the operator's OAuth app
    )

    def __init__(self, transport: httpx.BaseTransport | None = None) -> None:
        self._transport = transport  # tests inject a fake Alpaca here

    def open(self, credentials: Mapping[str, str], mode: Mode, **context: Any) -> AlpacaAdapter:
        token = credentials.get("oauth_token")
        return AlpacaAdapter(
            "" if token else credentials["key_id"],
            "" if token else credentials["secret_key"],
            oauth_token=token,
            account_label=context.get("account") or "default",  # the keychain uses the same
            feed=credentials.get("feed") or "iex",
            trading_url=LIVE_URL if mode == "live" else PAPER_URL,
            transport=self._transport,
            mode=mode,
        )

    def validate(
        self, credentials: Mapping[str, str], mode: Mode, **context: Any
    ) -> ValidationResult:
        try:
            adapter = self.open(credentials, mode, account=context.get("account"))
            raw = adapter._request(adapter._trading, "GET", "/v2/account")
        except Exception as exc:
            return ValidationResult(ok=False, error=f"{type(exc).__name__}: {exc}")
        if raw.get("trading_blocked") or raw.get("account_blocked"):
            return ValidationResult(ok=False, error="this Alpaca account is blocked from trading")
        return ValidationResult(
            ok=True, identity=f"Alpaca {mode} account {raw.get('account_number', '')}".strip()
        )

    # -- OAuth (see opentrader.connectors.oauth) ---------------------------------------
    def oauth_authorize_url(self, client_id: str, redirect_uri: str, state: str, mode: Mode) -> str:
        query = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "state": state,
            "scope": SCOPES,
            "env": mode,  # always named: left out, Alpaca asks for live and paper both
        }
        return f"{AUTHORIZE_URL}?{urlencode(query, quote_via=quote)}"

    def oauth_exchange(self, app: Any, code: str, redirect_uri: str) -> str:
        """The access token for an authorization code."""
        form = {
            "grant_type": "authorization_code",
            "code": code,
            "client_id": app.client_id,
            "client_secret": app.client_secret,
            "redirect_uri": redirect_uri,
        }
        with httpx.Client(transport=self._transport, timeout=15.0) as http:
            resp = http.post(TOKEN_URL, data=form, headers={"Accept": "application/json"})
        try:
            body = resp.json()
        except ValueError:
            body = {}
        if resp.status_code >= 400 or not body.get("access_token"):
            why = body.get("error_description") or body.get("error") or body.get("message")
            raise AlpacaAuthError(resp.status_code, str(why or "no access token")[:200])
        return str(body["access_token"])


__all__ = [
    "AlpacaAdapter",
    "AlpacaAuthError",
    "AlpacaConnector",
    "AlpacaError",
    "AlpacaNotFound",
]
