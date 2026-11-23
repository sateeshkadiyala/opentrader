"""A small in-memory stand-in for Alpaca's REST APIs, for tests and offline demos.

It speaks the endpoints the adapter uses, with Alpaca's JSON shapes, through an
`httpx.MockTransport`. Market orders fill at the ask (buys) or bid (sells); limit orders fill
when marketable and otherwise stay `new`, and are re-checked when orders are listed. Sell
stops fill at the market once the price falls to the stop. Bracket and OTO orders get their
legs at submission, `held` until the buy fills; when one leg fills the other is canceled.
Listings nest the legs under their parent, as Alpaca does with `nested=true`.

Option contracts are prices keyed by OCC symbol: they cost 100 times their price, can be sold
short (Alpaca's own options level is not modeled), and have chains and snapshots. Multi-leg
orders (`order_class` "mleg") fill whole when the legs' prices net to the limit or better
(positive a debit, negative a credit), at the limit, with each leg's own fill price.

Crypto pairs are prices keyed like "BTC/USD": GTC or IOC market and limit orders only, no
short selling, positions listed as BTCUSD, and quotes and bars from the crypto data paths.

OAuth: `grant(authorize_url)` plays the user pressing Allow on Alpaca's page (it checks the
client id and returns the redirect address with a one-time code), `/oauth/token` swaps the
code for a token (checking the client secret and the redirect URI), and calls then take
`Authorization: Bearer <token>`, on the host of the env it was granted for only.
`revoke(token)` plays the user removing the app at Alpaca.
"""

from __future__ import annotations

import json
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

from opentrader.core import is_option_symbol, parse_occ


def _crypto(symbol: str) -> bool:
    return "/" in symbol


def _asset(symbol: str) -> str:
    if is_option_symbol(symbol):
        return "us_option"
    return "crypto" if _crypto(symbol) else "us_equity"


def _mult(symbol: str) -> int:
    return 100 if is_option_symbol(symbol) else 1


def _iso(when: datetime) -> str:
    return when.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f123Z")  # nanosecond-style


class FakeAlpaca:
    def __init__(self, cash: Decimal = Decimal("100000"), **prices: float) -> None:
        self.cash = cash
        self.last_equity = cash  # equity at the last close: where the account started
        self.prices = {s: Decimal(str(p)) for s, p in (prices or {"AAPL": 100}).items()}
        self.positions: dict[str, tuple[Decimal, Decimal]] = {}
        self.orders: dict[str, dict[str, Any]] = {}
        self.requests: list[httpx.Request] = []
        self.key_id = "PKTEST"
        self.secret = "secret"
        self.now = datetime(2026, 10, 15, 16, 0, tzinfo=UTC)
        # Non-trade activities, as Alpaca lists them: a test adds exercises, assignments and
        # expiries here (see `AlpacaAdapter.settlements`).
        self.activities: list[dict[str, Any]] = []
        self.splits: dict[str, float] = {}  # symbol -> ratio of a split on the latest bar's day
        self.client_id, self.client_secret = "fake-client", "fake-client-secret"
        self.codes: dict[str, dict[str, str]] = {}  # code -> what was granted
        self.tokens: dict[str, str] = {}  # access token -> its env (paper or live)
        # News articles, as Alpaca's news API gives them: a test adds them here
        self.news: list[dict[str, Any]] = []

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    # -- routing -----------------------------------------------------------------------
    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path == "/oauth/token" and request.url.host == "api.alpaca.markets":
            return self._token(request)
        if not self._authorized(request):
            return self._json(401, {"code": 40110000, "message": "request is not authorized"})
        path, method = request.url.path, request.method
        parts = path.strip("/").split("/")
        if request.url.host.startswith("data.") and parts[:3] == [
            "v1beta1",
            "options",
            "snapshots",
        ]:
            if len(parts) == 4:
                return self._option_snapshots(underlying=parts[3], request=request)
            return self._option_snapshots(request=request)
        if path == "/v2/options/contracts":
            return self._contracts(request)
        if request.url.host.startswith("data.") and path == "/v1beta1/news":
            return self._news(request)
        if request.url.host.startswith("data.") and parts[:3] == ["v1beta3", "crypto", "us"]:
            return self._crypto_data(parts[3] if len(parts) > 3 else "", request)
        if request.url.host.startswith("data."):
            if len(parts) == 4 and parts[:2] == ["v2", "stocks"] and parts[3] == "snapshot":
                return self._snapshot(parts[2])
            if len(parts) == 4 and parts[:2] == ["v2", "stocks"] and parts[3] == "bars":
                return self._bars(parts[2], request)
            return self._json(404, {"message": "not found"})
        if path == "/v2/account/activities":
            kinds = set(request.url.params.get("activity_types", "").split(","))
            return self._json(200, [a for a in self.activities if a["activity_type"] in kinds])
        if path == "/v2/account":
            return self._json(200, self._account())
        if path == "/v2/positions":
            return self._json(200, self._positions())
        if path == "/v2/orders" and method == "POST":
            body = json.loads(request.content)
            sent = body.get("client_order_id")
            if any(o["client_order_id"] == sent for o in self.orders.values()):
                return self._json(422, {"message": "client_order_id must be unique"})
            return self._submit(body)
        if path == "/v2/orders:by_client_order_id":
            self._work()
            wanted = request.url.params.get("client_order_id")
            found = [o for o in self.orders.values() if o["client_order_id"] == wanted]
            if not found:
                return self._json(404, {"code": 40410000, "message": "order not found"})
            return self._json(200, found[0])
        if path == "/v2/orders" and method == "GET":
            self._work()
            status = request.url.params.get("status", "open")
            rows = [
                o
                for o in self.orders.values()
                if "_parent" not in o and (status == "all" or self._is_open(o))
            ]
            limit = min(int(request.url.params.get("limit", 50)), 500)  # Alpaca's default, cap
            return self._json(200, list(reversed(rows))[:limit])
        if len(parts) == 3 and parts[:2] == ["v2", "orders"]:
            order = self.orders.get(parts[2])
            if order is None:
                return self._json(404, {"code": 40410000, "message": "order not found"})
            if method == "DELETE":
                if not self._is_open(order):
                    return self._json(
                        422, {"message": f"order is already in {order['status']} state"}
                    )
                for leg in [order, *order.get("legs", [])]:
                    if self._is_open(leg) or leg["status"] == "held":
                        leg["status"] = "canceled"
                return httpx.Response(204)
            return self._json(200, order)
        return self._json(404, {"message": "not found"})

    def _authorized(self, request: httpx.Request) -> bool:
        bearer = request.headers.get("Authorization", "")
        if bearer.startswith("Bearer "):
            env = self.tokens.get(bearer[7:])
            host = request.url.host
            if env is None or host.startswith("data."):
                return env is not None
            return host.startswith("paper-") == (env == "paper")
        return (
            request.headers.get("APCA-API-KEY-ID") == self.key_id
            and request.headers.get("APCA-API-SECRET-KEY") == self.secret
        )

    # -- OAuth -------------------------------------------------------------------------
    def grant(self, authorize_url: str) -> str:
        """The user allows access on Alpaca's page: the address the browser goes to next."""
        url = urlsplit(authorize_url)
        assert (url.scheme, url.netloc, url.path) == (
            "https",
            "app.alpaca.markets",
            "/oauth/authorize",
        )
        q = {k: v[-1] for k, v in parse_qs(url.query).items()}
        assert q.get("response_type") == "code" and q.get("client_id") == self.client_id
        code = secrets.token_urlsafe(12)
        self.codes[code] = {"redirect_uri": q["redirect_uri"], "env": q.get("env", "")}
        back = {"code": code, **({"state": q["state"]} if "state" in q else {})}
        return f"{q['redirect_uri']}?{urlencode(back)}"

    def revoke(self, token: str) -> None:
        self.tokens.pop(token, None)

    def _token(self, request: httpx.Request) -> httpx.Response:
        form = {k: v[-1] for k, v in parse_qs(request.content.decode()).items()}
        if (form.get("client_id"), form.get("client_secret")) != (
            self.client_id,
            self.client_secret,
        ):
            return self._json(401, {"error": "invalid_client"})
        granted = self.codes.pop(form.get("code", ""), None)  # each code works once
        if form.get("grant_type") != "authorization_code" or granted is None:
            return self._json(400, {"error": "invalid_grant"})
        if form.get("redirect_uri") != granted["redirect_uri"]:
            return self._json(400, {"error": "invalid_grant", "error_description": "redirect"})
        token = f"fake-token-{secrets.token_hex(8)}"
        self.tokens[token] = granted["env"] or "paper"
        return self._json(200, {"access_token": token, "token_type": "bearer", "scope": "trading"})

    @staticmethod
    def _json(status: int, body: Any) -> httpx.Response:
        return httpx.Response(status, json=body)

    @staticmethod
    def _is_open(order: dict[str, Any]) -> bool:
        return order["status"] in ("new", "accepted", "partially_filled")

    # -- trading -----------------------------------------------------------------------
    def _reserved(self) -> Decimal:
        return sum(
            (
                Decimal(o["limit_price"]) * Decimal(o["qty"]) * self._order_mult(o)
                for o in self.orders.values()
                if self._is_open(o) and o["side"] == "buy" and o.get("limit_price")
            ),
            Decimal(0),
        )

    @staticmethod
    def _order_mult(order: dict[str, Any]) -> int:
        return 100 if order.get("order_class") == "mleg" else _mult(order["symbol"])

    def _account(self) -> dict[str, Any]:
        equity = self.cash + sum(
            (self.prices[s] * q * _mult(s) for s, (q, _) in self.positions.items()), Decimal(0)
        )
        return {
            "id": "c0ffee00-0000-4000-8000-000000000000",
            "account_number": "PA3FAKE0001",
            "status": "ACTIVE",
            "currency": "USD",
            "cash": str(self.cash),
            "equity": str(equity),
            "last_equity": str(self.last_equity),
            "buying_power": str(self.cash - self._reserved()),
            "trading_blocked": False,
            "account_blocked": False,
        }

    def _positions(self) -> list[dict[str, Any]]:
        return [
            {
                "symbol": s.replace("/", ""),  # Alpaca lists crypto positions as BTCUSD
                "qty": str(abs(q)),
                "side": "long" if q > 0 else "short",
                "avg_entry_price": str(a),
                "market_value": str(self.prices[s] * q * _mult(s)),
                "asset_class": _asset(s),
            }
            for s, (q, a) in sorted(self.positions.items())
        ]

    def _submit_mleg(self, body: dict[str, Any]) -> httpx.Response:
        legs = body.get("legs") or []
        if len(legs) < 2 or body.get("type") != "limit" or body.get("limit_price") is None:
            return self._json(422, {"message": "mleg orders need two legs or more and a limit"})
        for leg in legs:
            if leg.get("symbol") not in self.prices or not is_option_symbol(leg["symbol"]):
                return self._json(422, {"message": f"asset {leg.get('symbol')} not found"})
        qty, net = Decimal(body["qty"]), Decimal(body["limit_price"])
        if net > 0 and net * qty * 100 > self.cash - self._reserved():
            return self._json(403, {"message": "insufficient buying power"})
        order: dict[str, Any] = {
            "id": str(uuid.uuid4()),
            "client_order_id": body.get("client_order_id") or str(uuid.uuid4()),
            "symbol": "",
            "asset_class": "",
            "order_class": "mleg",
            "qty": body["qty"],
            "filled_qty": "0",
            "filled_avg_price": None,
            "side": "buy" if net > 0 else "sell",
            "type": "limit",
            "order_type": "limit",
            "time_in_force": body["time_in_force"],
            "limit_price": body["limit_price"],
            "status": "new",
            "submitted_at": _iso(self.now),
            "legs": [
                {
                    "id": str(uuid.uuid4()),
                    "symbol": leg["symbol"],
                    "asset_class": "us_option",
                    "order_class": "mleg",
                    "side": leg["side"],
                    "ratio_qty": leg.get("ratio_qty", "1"),
                    "position_intent": leg.get("position_intent"),
                    "qty": str(qty * Decimal(leg.get("ratio_qty", "1"))),
                    "filled_qty": "0",
                    "filled_avg_price": None,
                    "status": "new",
                }
                for leg in legs
            ],
        }
        self.orders[order["id"]] = order
        self._try_fill(order)
        return self._json(200, order)

    def _fill_mleg(self, order: dict[str, Any]) -> None:
        legs = order["legs"]
        prices = [self.prices[leg["symbol"]] for leg in legs]
        sign = [1 if leg["side"] == "buy" else -1 for leg in legs]
        ratio = [Decimal(leg["ratio_qty"]) for leg in legs]
        paid = sum((p * r * k for p, r, k in zip(prices, ratio, sign, strict=True)), Decimal(0))
        limit = Decimal(order["limit_price"])  # positive a debit, negative a credit
        if paid > limit:
            return
        first = sign.index(1)  # filled at the limit: the room goes to the first bought leg
        prices[first] += (limit - paid) / ratio[first]
        for leg, price in zip(legs, prices, strict=True):
            self._apply(leg["symbol"], leg["side"], Decimal(leg["qty"]), price)
            leg.update(
                status="filled",
                filled_qty=leg["qty"],
                filled_avg_price=str(price),
                filled_at=_iso(self.now),
            )
        order.update(
            status="filled",
            filled_qty=order["qty"],
            filled_avg_price=str(limit),
            filled_at=_iso(self.now),
        )

    def _apply(self, symbol: str, side: str, qty: Decimal, price: Decimal) -> None:
        held, avg = self.positions.get(symbol, (Decimal(0), Decimal(0)))
        change = qty if side == "buy" else -qty
        self.cash -= change * price * _mult(symbol)
        new = held + change
        if not new:
            self.positions.pop(symbol, None)
        elif held == 0 or (held > 0) == (change > 0):
            self.positions[symbol] = (new, (abs(held) * avg + qty * price) / abs(new))
        else:
            self.positions[symbol] = (new, avg)

    def _submit(self, body: dict[str, Any]) -> httpx.Response:
        if body.get("order_class") == "mleg":
            return self._submit_mleg(body)
        symbol, qty = body["symbol"], Decimal(body["qty"])
        if symbol not in self.prices:
            return self._json(422, {"message": f"asset {symbol} not found"})
        if _crypto(symbol):
            if body["time_in_force"] not in ("gtc", "ioc"):
                return self._json(422, {"message": "invalid crypto time_in_force"})
            if body["type"] not in ("market", "limit", "stop_limit") or body.get("order_class"):
                return self._json(422, {"message": "invalid crypto order type"})
        held = self.positions.get(symbol, (Decimal(0),))[0]
        if body["side"] == "sell" and qty > held and not is_option_symbol(symbol):
            return self._json(403, {"message": "insufficient qty available for order"})
        price = Decimal(body["limit_price"]) if body.get("limit_price") else self.prices[symbol]
        if body["side"] == "buy" and price * qty * _mult(symbol) > self.cash - self._reserved():
            return self._json(403, {"message": "insufficient buying power"})
        order = {
            "id": str(uuid.uuid4()),
            "client_order_id": body.get("client_order_id") or str(uuid.uuid4()),
            "symbol": symbol,
            "asset_class": _asset(symbol),
            "qty": body["qty"],
            "filled_qty": "0",
            "filled_avg_price": None,
            "side": body["side"],
            "type": body["type"],
            "order_type": body["type"],
            "time_in_force": body["time_in_force"],
            "limit_price": body.get("limit_price"),
            "stop_price": body.get("stop_price"),
            "status": "new",
            "submitted_at": _iso(self.now),
        }
        order_class = body.get("order_class")
        if order_class in ("bracket", "oto"):
            order["order_class"] = order_class
            order["legs"] = []
            legs = []
            if body.get("take_profit"):
                legs.append(("limit", body["take_profit"]["limit_price"], None))
            if body.get("stop_loss"):
                legs.append(("stop", None, body["stop_loss"]["stop_price"]))
            for kind, limit, stop in legs:
                leg = {
                    **order,
                    "id": str(uuid.uuid4()),
                    "client_order_id": str(uuid.uuid4()),
                    "side": "sell",
                    "type": kind,
                    "order_type": kind,
                    "limit_price": limit,
                    "stop_price": stop,
                    "status": "held",
                    "_parent": order["id"],
                }
                leg.pop("legs")
                leg.pop("order_class")
                order["legs"].append(leg)
                self.orders[leg["id"]] = leg
        self.orders[order["id"]] = order
        self._try_fill(order)
        return self._json(200, order)

    def _try_fill(self, order: dict[str, Any]) -> None:
        if order.get("order_class") == "mleg":
            return self._fill_mleg(order)
        price = self.prices[order["symbol"]]
        if order["type"] == "stop":
            if price > Decimal(order["stop_price"]):
                return
        elif order["type"] == "stop_limit":  # sells only, as opentrader sends them
            if not order.get("_triggered") and price > Decimal(order["stop_price"]):
                return
            order["_triggered"] = True
            if price < Decimal(order["limit_price"]):
                return
        elif order["type"] == "limit":
            limit = Decimal(order["limit_price"])
            ok = price <= limit if order["side"] == "buy" else price >= limit
            if not ok:
                return
            price = limit
        self._apply(order["symbol"], order["side"], Decimal(order["qty"]), price)
        order.update(
            status="filled",
            filled_qty=order["qty"],
            filled_avg_price=str(price),
            filled_at=_iso(self.now),
        )
        for leg in order.get("legs", []):  # the buy filled: its legs go live
            leg["status"] = "new"
        parent = self.orders.get(order.get("_parent", ""))
        for sibling in parent.get("legs", []) if parent else []:
            if sibling is not order and self._is_open(sibling):
                sibling["status"] = "canceled"

    def _work(self) -> None:
        for order in list(self.orders.values()):
            # Orders a test adds by hand (as if placed in Alpaca's app) are left alone.
            parent = self.orders.get(order.get("_parent", ""), order)
            if self._is_open(order) and parent["client_order_id"].startswith("ot-"):
                self._try_fill(order)

    # -- market data -------------------------------------------------------------------
    def _news(self, request: httpx.Request) -> httpx.Response:
        wanted = set(request.url.params.get("symbols", "").split(","))
        start = request.url.params.get("start", "")
        rows = [
            n
            for n in self.news
            if wanted & set(n.get("symbols", [])) and n.get("created_at", "") >= start
        ]
        rows.sort(key=lambda n: n.get("created_at", ""))
        return self._json(200, {"news": rows, "next_page_token": None})

    def _snapshot(self, symbol: str) -> httpx.Response:
        if symbol not in self.prices:
            return self._json(404, {"message": f"no data for {symbol}"})
        p = str(self.prices[symbol])
        stamp = _iso(self.now)
        return self._json(
            200,
            {
                "symbol": symbol,
                "latestTrade": {"p": float(p), "s": 100, "t": stamp},
                "latestQuote": {"bp": float(p), "ap": float(p), "bs": 1, "as": 1, "t": stamp},
            },
        )

    def _bars(self, symbol: str, request: httpx.Request) -> httpx.Response:
        if symbol not in self.prices:
            return self._json(404, {"message": f"no data for {symbol}"})
        days = [self.now - timedelta(days=n) for n in range(3, 0, -1)]
        # Alpaca serves raw prices unless asked to adjust: bars before a split stay unsplit
        raw = request.url.params.get("adjustment", "raw") not in ("split", "all")
        bars = []
        for i, d in enumerate(days):
            base = float(self.prices[symbol])
            if raw and i < len(days) - 1:
                base *= self.splits.get(symbol, 1)
            bars.append(
                {
                    "t": d.strftime("%Y-%m-%dT04:00:00Z"),
                    "o": base,
                    "h": base + 1,
                    "l": base - 1,
                    "c": base + 0.5,
                    "v": 1000 + i,
                    "n": 10,
                    "vw": base,
                }
            )
        token = request.url.params.get("page_token")
        if token is None:  # two pages, to exercise pagination
            return self._json(200, {"bars": bars[:2], "symbol": symbol, "next_page_token": "p2"})
        return self._json(200, {"bars": bars[2:], "symbol": symbol, "next_page_token": None})

    def _crypto_data(self, kind: str, request: httpx.Request) -> httpx.Response:
        wanted = [s for s in request.url.params.get("symbols", "").split(",") if s]
        known = [s for s in wanted if s in self.prices and _crypto(s)]
        stamp = _iso(self.now)
        if kind == "snapshots":
            snaps = {}
            for s in known:
                p = float(self.prices[s])
                snaps[s] = {
                    "latestTrade": {"p": p, "s": 0.5, "t": stamp},
                    "latestQuote": {"bp": p - 5, "ap": p + 5, "bs": 1, "as": 1, "t": stamp},
                }
            return self._json(200, {"snapshots": snaps})
        if kind == "bars":
            out = {}
            for s in known:
                base = float(self.prices[s])
                out[s] = [
                    {
                        "t": (self.now - timedelta(days=n)).strftime("%Y-%m-%dT00:00:00Z"),
                        "o": base,
                        "h": base + 10,
                        "l": base - 10,
                        "c": base + 5,
                        "v": 12.5,
                    }
                    for n in range(3, 0, -1)
                ]
            return self._json(200, {"bars": out, "next_page_token": None})
        return self._json(404, {"message": "not found"})

    # -- options -----------------------------------------------------------------------
    def _option_snapshot(self, symbol: str) -> dict[str, Any]:
        p = float(self.prices[symbol])
        stamp = _iso(self.now)
        return {
            "latestTrade": {"p": p, "s": 1, "t": stamp},
            "latestQuote": {"bp": round(p - 0.05, 2), "ap": round(p + 0.05, 2), "t": stamp},
            "impliedVolatility": 0.31,
            "greeks": {"delta": 0.5 if "C" in symbol[-9:] else -0.5},
            "dailyBar": {"v": 120},
        }

    def _option_snapshots(
        self, request: httpx.Request, underlying: str | None = None
    ) -> httpx.Response:
        if underlying is None:
            wanted = request.url.params.get("symbols", "").split(",")
            symbols = [s for s in wanted if s in self.prices and is_option_symbol(s)]
        else:
            expiry = request.url.params.get("expiration_date")
            symbols = [
                s
                for s in self.prices
                if is_option_symbol(s)
                and parse_occ(s).underlying == underlying
                and (expiry is None or parse_occ(s).expiry.date().isoformat() == expiry)
            ]
        snaps = {s: self._option_snapshot(s) for s in symbols}
        return self._json(200, {"snapshots": snaps, "next_page_token": None})

    def _contracts(self, request: httpx.Request) -> httpx.Response:
        underlying = request.url.params.get("underlying_symbols", "")
        rows = []
        for s in self.prices:
            if is_option_symbol(s) and parse_occ(s).underlying == underlying:
                o = parse_occ(s)
                rows.append(
                    {
                        "symbol": s,
                        "expiration_date": o.expiry.date().isoformat(),
                        "strike_price": str(o.strike),
                        "type": o.right.value,
                    }
                )
        return self._json(200, {"option_contracts": rows, "next_page_token": None})
