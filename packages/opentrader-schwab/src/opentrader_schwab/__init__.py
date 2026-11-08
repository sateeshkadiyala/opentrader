"""Charles Schwab for opentrader: one adapter serving the broker and market data ports.

Talks to Schwab's Trader API (api.schwabapi.com) with httpx. Schwab's API has no paper
trading, so this connector is live only: the ref is `schwab:live` (or `schwab:live-ira`, ...),
and its orders stay blocked until `opentrader live enable schwab:live`.

Signing in: you register an app at developer.schwab.com (Schwab approves it, which takes a few
days) with the callback URL `https://127.0.0.1:8182`. `opentrader connect schwab:live` asks
for the app key and secret, opens Schwab's login page, and asks you to paste the address the
browser lands on afterwards (the page itself won't load; that's expected). The tokens are kept
in the OS keychain and refreshed on their own. Schwab ends a sign-in after 7 days, after which
`connect` asks you to sign in again.

What it trades: US stocks and ETFs, as market, limit, stop and stop-limit orders, day or good
until canceled. A buy with a stop-loss and/or take-profit goes in as one TRIGGER order whose
exits (OCO when both) Schwab places once the buy fills. Options are not traded here yet.

Schwab names orders with numbers; the exits of a bracket are listed under their buy with the
buy's id as their parent.
"""

from __future__ import annotations

import base64
import dataclasses
import json
import logging
import secrets
import threading
import time
import webbrowser
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Literal
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

from opentrader.connectors import AuthField, ConnectorDescriptor, Mode, ValidationResult
from opentrader.connectors.credentials import KEYRING_SERVICE, require_keychain
from opentrader.core import (
    Account,
    ApprovedOrder,
    AssetClass,
    Bar,
    Instrument,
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
)

log = logging.getLogger(__name__)

API_URL = "https://api.schwabapi.com"
AUTHORIZE_URL = f"{API_URL}/v1/oauth/authorize"
TOKEN_URL = f"{API_URL}/v1/oauth/token"
DEFAULT_CALLBACK = "https://127.0.0.1:8182"
SIGN_IN_DAYS = 7  # Schwab's refresh tokens last a week
LEEWAY = 60  # refresh this many seconds before the access token runs out
ORDER_DAYS = 60  # how far back orders are listed

# Schwab's order states, folded into the few the gate and journal reason about.
STATUSES = {
    "AWAITING_PARENT_ORDER": OrderStatus.PENDING,
    "AWAITING_CONDITION": OrderStatus.PENDING,
    "AWAITING_STOP_CONDITION": OrderStatus.OPEN,
    "AWAITING_MANUAL_REVIEW": OrderStatus.PENDING,
    "AWAITING_RELEASE_TIME": OrderStatus.PENDING,
    "PENDING_ACTIVATION": OrderStatus.PENDING,
    "PENDING_ACKNOWLEDGEMENT": OrderStatus.PENDING,
    "PENDING_RECALL": OrderStatus.PENDING,
    "NEW": OrderStatus.PENDING,
    "ACCEPTED": OrderStatus.OPEN,
    "QUEUED": OrderStatus.OPEN,
    "WORKING": OrderStatus.OPEN,
    "AWAITING_UR_OUT": OrderStatus.OPEN,
    "PENDING_CANCEL": OrderStatus.OPEN,
    "PENDING_REPLACE": OrderStatus.OPEN,
    "FILLED": OrderStatus.FILLED,
    "CANCELED": OrderStatus.CANCELED,
    "REPLACED": OrderStatus.CANCELED,
    "EXPIRED": OrderStatus.EXPIRED,
    "REJECTED": OrderStatus.REJECTED,
}
ORDER_TYPES = {
    OrderType.MARKET: "MARKET",
    OrderType.LIMIT: "LIMIT",
    OrderType.STOP: "STOP",
    OrderType.STOP_LIMIT: "STOP_LIMIT",
}
DURATIONS = {
    TimeInForce.DAY: "DAY",
    TimeInForce.GTC: "GOOD_TILL_CANCEL",
    TimeInForce.FOK: "FILL_OR_KILL",
    TimeInForce.IOC: "IMMEDIATE_OR_CANCEL",
}
# price history: (frequencyType, frequency, periodType)
HISTORY = {
    Timeframe.M1: ("minute", 1, "day"),
    Timeframe.M5: ("minute", 5, "day"),
    Timeframe.M15: ("minute", 15, "day"),
    Timeframe.H1: ("minute", 30, "day"),  # Schwab's longest intraday bar; merged to hours
    Timeframe.D1: ("daily", 1, "year"),
    Timeframe.W1: ("weekly", 1, "year"),
}
EQUITY_TYPES = {"EQUITY", "COLLECTIVE_INVESTMENT", "ETF"}


class SchwabError(Exception):
    def __init__(self, status: int, message: str) -> None:
        self.status = status
        super().__init__(f"Schwab {status}: {message}")


class SchwabNotFound(SchwabError, LookupError):
    pass


class SchwabLoginRequired(PermissionError):
    """No usable sign-in: the user runs `opentrader connect schwab:<account>` again."""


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
    return d if d is not None and d > 0 else None


def _millis(value: Any) -> datetime | None:
    if not isinstance(value, int | float) or isinstance(value, bool) or value <= 0:
        return None
    return datetime.fromtimestamp(value / 1000, UTC)


def _when(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    text = value.replace("Z", "+00:00")
    if len(text) >= 5 and text[-5] in "+-" and text[-3] != ":":  # +0000 -> +00:00
        text = f"{text[:-2]}:{text[-2:]}"
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _iso(when: datetime) -> str:
    return when.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _qty(value: Decimal) -> int | float:
    return int(value) if value == value.to_integral_value() else float(value)


# --- sign-in --------------------------------------------------------------------------


def tokens_user(account: str) -> str:
    return f"schwab:{account}:tokens"


class KeychainTokens:
    """Schwab's tokens for one account, as one JSON entry in the OS keychain."""

    def __init__(self, backend: Any | None = None) -> None:
        self._backend = backend

    def get(self, account: str) -> dict[str, Any] | None:
        try:
            raw = require_keychain(self._backend).get_password(
                KEYRING_SERVICE, tokens_user(account)
            )
        except Exception:
            return None
        try:
            data = json.loads(raw) if raw else None
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    def set(self, account: str, tokens: Mapping[str, Any]) -> None:
        require_keychain(self._backend).set_password(
            KEYRING_SERVICE, tokens_user(account), json.dumps(dict(tokens))
        )

    def delete(self, account: str) -> bool:
        try:
            require_keychain(self._backend).delete_password(KEYRING_SERVICE, tokens_user(account))
        except Exception:
            return False
        return True


def authorize_url(app_key: str, callback: str, state: str) -> str:
    query = {"response_type": "code", "client_id": app_key, "redirect_uri": callback}
    return f"{AUTHORIZE_URL}?{urlencode({**query, 'state': state})}"


def code_from(pasted: str, callback: str, state: str) -> str:
    """The authorization code in the address the browser landed on after signing in."""
    url = urlsplit(pasted.strip())
    expected = urlsplit(callback)
    if (url.scheme, url.netloc) != (expected.scheme, expected.netloc):
        raise SchwabLoginRequired(
            f"that address isn't your callback URL ({callback}); paste the whole address "
            "from the browser after signing in"
        )
    query = {k: v[0] for k, v in parse_qs(url.query).items()}
    if query.get("state") != state:
        raise SchwabLoginRequired("that address is from another sign-in; start again")
    if not query.get("code"):
        reason = query.get("error_description") or query.get("error") or "no code in it"
        raise SchwabLoginRequired(f"sign-in was not completed: {reason[:200]}")
    return query["code"]  # parse_qs already decoded it (Schwab's codes end in %40)


class SchwabSession:
    """Access tokens for one account: refreshed before they run out, saved after each."""

    def __init__(
        self,
        app_key: str,
        app_secret: str,
        account: str,
        store: Any,
        http: httpx.Client,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.app_key, self.app_secret, self.account = app_key, app_secret, account
        self.store, self.http, self.clock = store, http, clock
        self._lock = threading.Lock()

    @property
    def _basic(self) -> str:
        pair = f"{self.app_key}:{self.app_secret}".encode()
        return "Basic " + base64.b64encode(pair).decode()

    def _token_request(self, data: Mapping[str, str]) -> dict[str, Any]:
        resp = self.http.post(
            TOKEN_URL,
            data=dict(data),
            headers={"Authorization": self._basic},
        )
        if resp.status_code >= 400:
            try:
                body = resp.json()
                why = body.get("error_description") or body.get("error") or resp.text
            except ValueError:
                why = resp.text
            raise SchwabLoginRequired(
                f"Schwab refused the sign-in ({resp.status_code}: {str(why)[:200]}); run "
                f"`opentrader connect schwab:{self.account}`"
            )
        return resp.json()

    def _save(self, body: Mapping[str, Any], signed_in_at: float) -> dict[str, Any]:
        now = self.clock()
        tokens = {
            "access_token": body["access_token"],
            "refresh_token": body.get("refresh_token"),
            "expires_at": now + float(body.get("expires_in") or 1800),
            "signed_in_at": signed_in_at,
        }
        self.store.set(self.account, tokens)
        return tokens

    def sign_in(self, code: str, callback: str) -> None:
        body = self._token_request(
            {"grant_type": "authorization_code", "code": code, "redirect_uri": callback}
        )
        self._save(body, self.clock())

    def access_token(self) -> str:
        with self._lock:
            tokens = self.store.get(self.account)
            if not tokens or not tokens.get("access_token"):
                raise SchwabLoginRequired(
                    f"not signed in to Schwab; run `opentrader connect schwab:{self.account}`"
                )
            now = self.clock()
            if now < float(tokens.get("expires_at") or 0) - LEEWAY:
                return tokens["access_token"]
            signed_in = float(tokens.get("signed_in_at") or 0)
            if not tokens.get("refresh_token") or now > signed_in + SIGN_IN_DAYS * 86400:
                raise SchwabLoginRequired(
                    f"the Schwab sign-in ran out (Schwab ends them after {SIGN_IN_DAYS} days); "
                    f"run `opentrader connect schwab:{self.account}`"
                )
            body = self._token_request(
                {"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"]}
            )
            if not body.get("refresh_token"):
                body = {**body, "refresh_token": tokens["refresh_token"]}
            return self._save(body, signed_in)["access_token"]

    def signed_in_until(self) -> datetime | None:
        tokens = self.store.get(self.account) or {}
        if not tokens.get("signed_in_at"):
            return None
        return datetime.fromtimestamp(float(tokens["signed_in_at"]) + SIGN_IN_DAYS * 86400, UTC)


# --- the adapter ----------------------------------------------------------------------


class SchwabAdapter:
    mode: Literal["paper", "live"] = "live"

    def __init__(
        self,
        session: SchwabSession,
        *,
        account_label: str = "live",
        account_number: str | None = None,
        http: httpx.Client | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.session = session
        self.http = http or session.http
        self.account_ref = f"schwab:{account_label}"
        self.wanted_number = account_number or None
        self._hash: str | None = None
        self._number: str | None = None
        self._clock = clock

    # -- HTTP --------------------------------------------------------------------------
    def _request(self, method: str, path: str, **kw: Any) -> httpx.Response:
        headers = {"Authorization": f"Bearer {self.session.access_token()}"}
        resp = self.http.request(method, f"{API_URL}{path}", headers=headers, **kw)
        if resp.status_code >= 400:
            try:
                body = resp.json()
                message = body.get("message") or body.get("error") or resp.text
                errors = body.get("errors")
                if isinstance(errors, list) and errors:
                    first = errors[0]
                    message = first.get("detail") or first.get("title") or message
            except (ValueError, AttributeError):
                message = resp.text
            if resp.status_code == 401:
                raise SchwabLoginRequired(
                    f"Schwab said the sign-in is no longer valid; run "
                    f"`opentrader connect {self.account_ref}`"
                )
            if resp.status_code == 404:
                raise SchwabNotFound(404, str(message)[:300])
            raise SchwabError(resp.status_code, str(message)[:300])
        return resp

    def _json(self, method: str, path: str, **kw: Any) -> Any:
        resp = self._request(method, path, **kw)
        return resp.json() if resp.content else None

    def account_numbers(self) -> list[dict[str, str]]:
        return self._json("GET", "/trader/v1/accounts/accountNumbers") or []

    def _account_hash(self) -> str:
        if self._hash is not None:
            return self._hash
        rows = self.account_numbers()
        if self.wanted_number:
            match = [r for r in rows if r.get("accountNumber") == self.wanted_number]
        else:
            match = rows if len(rows) == 1 else []
        if not match:
            listed = ", ".join(f"...{r.get('accountNumber', '')[-4:]}" for r in rows) or "none"
            if self.wanted_number:
                raise ValueError(
                    f"this Schwab login has no account {self.wanted_number} (it has {listed})"
                )
            raise ValueError(
                f"this Schwab login has {len(rows)} accounts ({listed}); run `opentrader "
                f"connect {self.account_ref}` and give the account number to trade"
            )
        self._hash, self._number = match[0]["hashValue"], match[0]["accountNumber"]
        return self._hash

    # -- BrokerPort --------------------------------------------------------------------
    def _securities_account(self, positions: bool = False) -> dict[str, Any]:
        params = {"fields": "positions"} if positions else {}
        body = self._json("GET", f"/trader/v1/accounts/{self._account_hash()}", params=params)
        return (body or {}).get("securitiesAccount") or {}

    def account(self) -> Account:
        a = self._securities_account()
        b = a.get("currentBalances") or {}
        cash = _dec(b.get("cashBalance"))
        if cash is None:
            cash = _dec(b.get("totalCash")) or Decimal(0)
        equity = _dec(b.get("liquidationValue")) or _dec(b.get("equity")) or cash
        if a.get("type") == "CASH":
            power = _dec(b.get("cashAvailableForTrading"))
        else:
            power = _dec(b.get("buyingPower"))
        return Account(
            self.account_ref,
            "USD",
            cash,
            equity,
            power if power is not None else cash,
            account_number=self._number or a.get("accountNumber"),
        )

    def positions(self) -> list[Position]:
        out = []
        for p in self._securities_account(positions=True).get("positions") or []:
            inst = p.get("instrument") or {}
            symbol = inst.get("symbol")
            if inst.get("assetType") not in EQUITY_TYPES or not symbol:
                log.warning("skipping Schwab position %s (%s)", symbol, inst.get("assetType"))
                continue
            qty = (_dec(p.get("longQuantity")) or Decimal(0)) - (
                _dec(p.get("shortQuantity")) or Decimal(0)
            )
            if not qty:
                continue
            out.append(
                Position(
                    self.account_ref,
                    Instrument(symbol),
                    qty,
                    _dec(p.get("averagePrice")) or Decimal(0),
                    _dec(p.get("marketValue")),
                )
            )
        return out

    def orders(self, status: OrderStatus | None = None) -> list[Order]:
        now = self._clock()
        params = {
            "fromEnteredTime": _iso(now - timedelta(days=ORDER_DAYS)),
            "toEnteredTime": _iso(now + timedelta(minutes=1)),
            "maxResults": 3000,
        }
        rows = self._json(
            "GET", f"/trader/v1/accounts/{self._account_hash()}/orders", params=params
        )
        orders: list[Order] = []
        for row in rows or []:
            self._flatten(row, None, orders)
        return [o for o in orders if status is None or o.status is status]

    def _flatten(self, row: Mapping[str, Any], parent: str | None, out: list[Order]) -> None:
        """An order and the orders under it: a TRIGGER's exits, an OCO's two legs."""
        own = str(row.get("orderId") or "")
        if row.get("orderStrategyType") != "OCO":  # an OCO is a wrapper, not an order
            try:
                order = self._order(row)
            except (KeyError, ValueError, ArithmeticError, IndexError) as exc:
                # one order this connector can't describe (an option placed in Schwab's own
                # app, say) must not break the listing, which every proposal reads
                log.warning("skipping Schwab order %s: %s", own, exc)
            else:
                if parent is not None:
                    order = dataclasses.replace(order, parent_id=parent)
                out.append(order)
        under = own if row.get("orderStrategyType") != "OCO" else parent
        for child in row.get("childOrderStrategies") or []:
            self._flatten(child, under or own or None, out)

    def _order(self, row: Mapping[str, Any], intent: OrderIntent | None = None) -> Order:
        if intent is None:
            intent = self._intent_from(row)
        filled = _dec(row.get("filledQuantity")) or Decimal(0)
        status = STATUSES.get(str(row.get("status")), OrderStatus.OPEN)
        if status is OrderStatus.OPEN and filled > 0:
            status = OrderStatus.PARTIALLY_FILLED
        return Order(
            str(row["orderId"]),
            intent,
            status,
            filled,
            _fill_price(row),
            _when(row.get("enteredTime")),
            {
                "schwab_status": row.get("status"),
                "reason": row.get("statusDescription") or "",
            },
            filled_at=_fill_time(row) if filled > 0 else None,
        )

    def _intent_from(self, row: Mapping[str, Any]) -> OrderIntent:
        leg = (row.get("orderLegCollection") or [])[0]
        inst = leg.get("instrument") or {}
        if inst.get("assetType") not in EQUITY_TYPES:
            raise ValueError(f"not a stock: {inst.get('assetType')}")
        instruction = str(leg.get("instruction", ""))
        side = Side.BUY if instruction.startswith("BUY") else Side.SELL
        kind = {v: k for k, v in ORDER_TYPES.items()}.get(str(row.get("orderType")))
        if kind is None:
            raise ValueError(f"order type {row.get('orderType')}")
        duration = {v: k for k, v in DURATIONS.items()}.get(
            str(row.get("duration")), TimeInForce.DAY
        )
        quantity = _dec(leg.get("quantity")) or _dec(row.get("quantity"))
        if quantity is None:
            raise ValueError("no quantity")
        return OrderIntent(
            self.account_ref,
            Instrument(inst["symbol"]),
            side,
            quantity,
            kind,
            limit_price=_dec(row.get("price")) if kind in _NEEDS_LIMIT else None,
            stop_price=_dec(row.get("stopPrice")) if kind in _NEEDS_STOP else None,
            time_in_force=duration,
            source="broker",
        )

    def order_spec(self, intent: OrderIntent) -> dict[str, Any]:
        """Schwab's JSON for an order, its exits attached when it is a bracket."""
        if intent.instrument.asset_class is not AssetClass.EQUITY:
            raise ValueError("the Schwab connector trades US stocks and ETFs only for now")
        if intent.time_in_force not in DURATIONS:
            raise ValueError(f"Schwab takes no {intent.time_in_force.value} orders")
        spec = _single(
            intent.instrument.symbol,
            "BUY" if intent.side is Side.BUY else "SELL",
            intent.quantity,
            intent.order_type,
            intent.limit_price,
            intent.stop_price,
            DURATIONS[intent.time_in_force],
        )
        if not intent.bracketed:
            return spec
        if intent.side is not Side.BUY:
            raise ValueError("Schwab brackets here protect buys only")
        exits = []
        if intent.take_profit is not None:
            exits.append(
                _single(
                    intent.instrument.symbol,
                    "SELL",
                    intent.quantity,
                    OrderType.LIMIT,
                    intent.take_profit,
                    None,
                    "GOOD_TILL_CANCEL",
                )
            )
        if intent.stop_loss is not None:
            exits.append(
                _single(
                    intent.instrument.symbol,
                    "SELL",
                    intent.quantity,
                    OrderType.STOP,
                    None,
                    intent.stop_loss,
                    "GOOD_TILL_CANCEL",
                )
            )
        spec["orderStrategyType"] = "TRIGGER"
        if len(exits) == 1:
            spec["childOrderStrategies"] = exits
        else:
            spec["childOrderStrategies"] = [
                {"orderStrategyType": "OCO", "childOrderStrategies": exits}
            ]
        return spec

    def submit(self, order: ApprovedOrder) -> Order:
        if not isinstance(order, ApprovedOrder):
            raise TypeError("SchwabAdapter.submit needs an ApprovedOrder from the governance layer")
        intent = order.intent
        if intent.legs:
            raise ValueError(
                "the Schwab connector takes no spreads yet (Alpaca and paper accounts do)"
            )
        spec = self.order_spec(intent)
        path = f"/trader/v1/accounts/{self._account_hash()}/orders"
        try:
            resp = self._request("POST", path, json=spec)
        except SchwabError as exc:
            if exc.status not in (400, 422):
                raise
            # Schwab refuses orders it won't take (buying power, a bad symbol) with 400;
            # report them as rejected orders, the same way the paper broker does
            return Order(
                f"rejected-{secrets.token_hex(6)}",
                intent,
                OrderStatus.REJECTED,
                submitted_at=self._clock(),
                broker_payload={"reason": str(exc)},
            )
        order_id = resp.headers.get("Location", "").rstrip("/").rsplit("/", 1)[-1]
        if not order_id.isdigit():
            # accepted, but Schwab didn't say under which number: report it pending
            return Order(
                f"unknown-{secrets.token_hex(6)}",
                intent,
                OrderStatus.PENDING,
                submitted_at=self._clock(),
                broker_payload={"reason": "Schwab gave no order number"},
            )
        try:
            row = self._json("GET", f"{path}/{order_id}")
        except (SchwabError, SchwabLoginRequired, httpx.HTTPError) as exc:
            # The order is placed: raising now would invite a second one. Report it pending
            # under its number; the next orders() read shows its status.
            why = str(exc) if isinstance(exc, SchwabError) else type(exc).__name__
            return Order(
                order_id,
                intent,
                OrderStatus.PENDING,
                submitted_at=self._clock(),
                broker_payload={"reason": f"placed; status not read yet ({why})"},
            )
        return self._order(row, intent)

    def cancel(self, order_id: str) -> Order:
        if not order_id.isdigit():
            raise SchwabNotFound(404, f"no Schwab order {order_id!r}")
        path = f"/trader/v1/accounts/{self._account_hash()}/orders/{order_id}"
        try:
            self._request("DELETE", path)
        except SchwabNotFound:
            raise
        except SchwabError as exc:
            if exc.status not in (400, 422):  # not cancelable: it already filled or ended
                raise
        return self._order(self._json("GET", path))

    # -- MarketDataPort ----------------------------------------------------------------
    def quote(self, instrument: Instrument) -> Quote:
        if instrument.asset_class is not AssetClass.EQUITY:
            raise LookupError("Schwab quotes here cover stocks and ETFs only")
        symbol = instrument.symbol
        body = self._json(
            "GET", "/marketdata/v1/quotes", params={"symbols": symbol, "fields": "quote"}
        )
        q = ((body or {}).get(symbol) or {}).get("quote") or {}
        bid, ask, last = (
            _price(q.get("bidPrice")),
            _price(q.get("askPrice")),
            _price(q.get("lastPrice")),
        )
        if bid is None and ask is None and last is None:
            raise LookupError(f"no Schwab quote for {symbol}")
        ts = _millis(q.get("tradeTime")) or _millis(q.get("quoteTime")) or self._clock()
        return Quote(instrument, bid=bid, ask=ask, last=last, ts=ts)

    def bars(
        self, instrument: Instrument, timeframe: Timeframe, start: datetime, end: datetime
    ) -> list[Bar]:
        if instrument.asset_class is not AssetClass.EQUITY:
            raise LookupError("Schwab bars here cover stocks and ETFs only")
        frequency_type, frequency, period_type = HISTORY[timeframe]
        params = {
            "symbol": instrument.symbol,
            "periodType": period_type,
            "frequencyType": frequency_type,
            "frequency": frequency,
            "startDate": int(start.timestamp() * 1000),
            "endDate": int(end.timestamp() * 1000),
            "needExtendedHoursData": "false",
        }
        try:
            body = self._json("GET", "/marketdata/v1/pricehistory", params=params)
        except SchwabError as exc:
            if exc.status in (400, 404):
                raise LookupError(f"no Schwab bars for {instrument.symbol}: {exc}") from None
            raise
        bars = []
        for c in (body or {}).get("candles") or []:
            o, h, low, close = (_dec(c.get(k)) for k in ("open", "high", "low", "close"))
            ts = _millis(c.get("datetime"))
            if ts is None or o is None or h is None or low is None or close is None:
                continue
            bars.append(
                Bar(
                    instrument, timeframe, ts, o, h, low, close, _dec(c.get("volume")) or Decimal(0)
                )
            )
        bars.sort(key=lambda b: b.ts)
        return _hourly(bars) if timeframe is Timeframe.H1 else bars

    def close(self) -> None:
        self.http.close()


_NEEDS_LIMIT = (OrderType.LIMIT, OrderType.STOP_LIMIT)
_NEEDS_STOP = (OrderType.STOP, OrderType.STOP_LIMIT)


def _single(
    symbol: str,
    instruction: str,
    quantity: Decimal,
    kind: OrderType,
    limit: Decimal | None,
    stop: Decimal | None,
    duration: str,
) -> dict[str, Any]:
    spec: dict[str, Any] = {
        "orderType": ORDER_TYPES[kind],
        "session": "NORMAL",
        "duration": duration,
        "orderStrategyType": "SINGLE",
        "orderLegCollection": [
            {
                "instruction": instruction,
                "quantity": _qty(quantity),
                "instrument": {"symbol": symbol, "assetType": "EQUITY"},
            }
        ],
    }
    if limit is not None:
        spec["price"] = str(limit)
    if stop is not None:
        spec["stopPrice"] = str(stop)
    return spec


def _fill_price(row: Mapping[str, Any]) -> Decimal | None:
    total, shares = Decimal(0), Decimal(0)
    for activity in row.get("orderActivityCollection") or []:
        for leg in activity.get("executionLegs") or []:
            price, qty = _dec(leg.get("price")), _dec(leg.get("quantity"))
            if price is not None and qty:
                total += price * qty
                shares += qty
    return (total / shares).quantize(Decimal("0.0001")) if shares else None


def _fill_time(row: Mapping[str, Any]) -> datetime | None:
    """When the order last filled: its latest execution, else when it closed."""
    times = [
        when
        for activity in row.get("orderActivityCollection") or []
        for leg in activity.get("executionLegs") or []
        if (when := _when(leg.get("time"))) is not None
    ]
    return max(times) if times else _when(row.get("closeTime"))


def _hourly(bars: list[Bar]) -> list[Bar]:
    """Half-hour bars merged into hour bars."""
    out: list[Bar] = []
    for bar in bars:
        hour = bar.ts.replace(minute=0, second=0, microsecond=0)
        if out and out[-1].ts == hour:
            last = out[-1]
            out[-1] = Bar(
                last.instrument,
                last.timeframe,
                hour,
                last.open,
                max(last.high, bar.high),
                min(last.low, bar.low),
                bar.close,
                last.volume + bar.volume,
            )
        else:
            out.append(
                Bar(
                    bar.instrument,
                    bar.timeframe,
                    hour,
                    bar.open,
                    bar.high,
                    bar.low,
                    bar.close,
                    bar.volume,
                )
            )
    return out


# --- the connector --------------------------------------------------------------------


class SchwabConnector:
    descriptor = ConnectorDescriptor(
        id="schwab",
        title="Charles Schwab",
        ports=frozenset({Port.BROKER, Port.MARKET_DATA}),
        asset_classes=frozenset({AssetClass.EQUITY}),
        modes=frozenset({"live"}),  # Schwab's API has no paper trading
        auth_fields=(
            AuthField("app_key", "App key from developer.schwab.com", env=("SCHWAB_APP_KEY",)),
            AuthField("app_secret", "App secret", secret=True, env=("SCHWAB_APP_SECRET",)),
            AuthField(
                "callback_url",
                "Callback URL",
                required=False,
                help="as registered with the app",
                default=DEFAULT_CALLBACK,
            ),
            AuthField(
                "account_number",
                "Account number to trade",
                required=False,
                help="needed when the login has more than one account",
            ),
        ),
        description="US stocks and ETFs in a live Schwab account: balances, positions, "
        "orders, quotes and bars. Live only (Schwab's API has no paper trading).",
        docs_url="https://developer.schwab.com/",
    )

    def __init__(
        self,
        transport: httpx.BaseTransport | None = None,
        store: Any | None = None,
        ask: Callable[[str], str] = input,
        open_browser: Callable[[str], Any] = webbrowser.open,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._transport = transport  # tests inject a fake Schwab here
        self._store = store if store is not None else KeychainTokens()
        self._ask = ask
        self._open_browser = open_browser
        self._clock = clock

    def _session(self, credentials: Mapping[str, str], account: str) -> SchwabSession:
        http = httpx.Client(transport=self._transport, timeout=20.0)
        return SchwabSession(
            credentials["app_key"],
            credentials["app_secret"],
            account,
            self._store,
            http,
            self._clock,
        )

    def open(self, credentials: Mapping[str, str], mode: Mode, **context: Any) -> SchwabAdapter:
        if mode != "live":
            raise ValueError("Schwab's API has no paper trading; use schwab:live")
        account = context.get("account") or "live"
        session = self._session(credentials, account)
        session.access_token()  # fail now, with the sign-in message, not on the first call
        return SchwabAdapter(
            session,
            account_label=account,
            account_number=credentials.get("account_number") or None,
        )

    def forget(self, account: str) -> list[str]:
        """`opentrader disconnect` also deletes the sign-in."""
        if self._store.delete(account):
            return [f"Deleted the Schwab sign-in for schwab:{account} from the OS keychain."]
        return []

    def validate(
        self, credentials: Mapping[str, str], mode: Mode, **context: Any
    ) -> ValidationResult:
        """Sign in through the browser (unless just checking), then list the accounts."""
        account = context.get("account") or "live"
        if mode != "live":
            return ValidationResult(ok=False, error="Schwab is live only; use schwab:live")
        try:
            session = self._session(credentials, account)
            if context.get("interactive", True):
                self._sign_in(session, credentials.get("callback_url") or DEFAULT_CALLBACK)
            adapter = SchwabAdapter(
                session,
                account_label=account,
                account_number=credentials.get("account_number") or None,
            )
            adapter._account_hash()
            number = adapter._number or ""
            until = session.signed_in_until()
        except Exception as exc:
            return ValidationResult(ok=False, error=f"{type(exc).__name__}: {exc}")
        when = f", signed in until {until:%Y-%m-%d}" if until else ""
        return ValidationResult(ok=True, identity=f"Schwab account ...{number[-4:]}{when}")

    def _sign_in(self, session: SchwabSession, callback: str) -> None:
        state = secrets.token_urlsafe(16)
        url = authorize_url(session.app_key, callback, state)
        print("Opening Schwab's sign-in page. If it doesn't open, visit:\n")
        print(f"  {url}\n")
        print(
            "Sign in and allow access. The browser then goes to your callback URL and shows "
            "an error page; that's expected."
        )
        try:
            self._open_browser(url)
        except Exception:
            pass
        pasted = self._ask("Paste the whole address from the browser's address bar: ")
        session.sign_in(code_from(pasted, callback, state), callback)


__all__ = [
    "SchwabAdapter",
    "SchwabConnector",
    "SchwabError",
    "SchwabLoginRequired",
    "SchwabNotFound",
    "SchwabSession",
    "authorize_url",
    "code_from",
]
