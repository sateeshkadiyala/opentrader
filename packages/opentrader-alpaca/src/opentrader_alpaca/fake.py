"""A small in-memory stand-in for Alpaca's REST APIs, for tests and offline demos.

It speaks the endpoints the adapter uses, with Alpaca's JSON shapes, through an
`httpx.MockTransport`. Market orders fill at the ask (buys) or bid (sells); limit orders fill
when marketable and otherwise stay `new`, and are re-checked when orders are listed. Sell
stops fill at the market once the price falls to the stop. Bracket and OTO orders get their
legs at submission, `held` until the buy fills; when one leg fills the other is canceled.
Listings nest the legs under their parent, as Alpaca does with `nested=true`.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx


def _iso(when: datetime) -> str:
    return when.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f123Z")  # nanosecond-style


class FakeAlpaca:
    def __init__(self, cash: Decimal = Decimal("100000"), **prices: float) -> None:
        self.cash = cash
        self.prices = {s: Decimal(str(p)) for s, p in (prices or {"AAPL": 100}).items()}
        self.positions: dict[str, tuple[Decimal, Decimal]] = {}
        self.orders: dict[str, dict[str, Any]] = {}
        self.requests: list[httpx.Request] = []
        self.key_id = "PKTEST"
        self.secret = "secret"
        self.now = datetime(2026, 10, 15, 16, 0, tzinfo=UTC)

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    # -- routing -----------------------------------------------------------------------
    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if (
            request.headers.get("APCA-API-KEY-ID") != self.key_id
            or request.headers.get("APCA-API-SECRET-KEY") != self.secret
        ):
            return self._json(401, {"code": 40110000, "message": "request is not authorized"})
        path, method = request.url.path, request.method
        parts = path.strip("/").split("/")
        if request.url.host.startswith("data."):
            if len(parts) == 4 and parts[:2] == ["v2", "stocks"] and parts[3] == "snapshot":
                return self._snapshot(parts[2])
            if len(parts) == 4 and parts[:2] == ["v2", "stocks"] and parts[3] == "bars":
                return self._bars(parts[2], request)
            return self._json(404, {"message": "not found"})
        if path == "/v2/account":
            return self._json(200, self._account())
        if path == "/v2/positions":
            return self._json(200, self._positions())
        if path == "/v2/orders" and method == "POST":
            return self._submit(json.loads(request.content))
        if path == "/v2/orders" and method == "GET":
            self._work()
            status = request.url.params.get("status", "open")
            rows = [
                o
                for o in self.orders.values()
                if "_parent" not in o and (status == "all" or self._is_open(o))
            ]
            return self._json(200, list(reversed(rows)))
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
                Decimal(o["limit_price"]) * Decimal(o["qty"])
                for o in self.orders.values()
                if self._is_open(o) and o["side"] == "buy" and o.get("limit_price")
            ),
            Decimal(0),
        )

    def _account(self) -> dict[str, Any]:
        equity = self.cash + sum(
            (self.prices[s] * q for s, (q, _) in self.positions.items()), Decimal(0)
        )
        return {
            "id": "c0ffee00-0000-4000-8000-000000000000",
            "account_number": "PA3FAKE0001",
            "status": "ACTIVE",
            "currency": "USD",
            "cash": str(self.cash),
            "equity": str(equity),
            "buying_power": str(self.cash - self._reserved()),
            "trading_blocked": False,
            "account_blocked": False,
        }

    def _positions(self) -> list[dict[str, Any]]:
        return [
            {
                "symbol": s,
                "qty": str(q),
                "side": "long",
                "avg_entry_price": str(a),
                "market_value": str(self.prices[s] * q),
                "asset_class": "us_equity",
            }
            for s, (q, a) in sorted(self.positions.items())
        ]

    def _submit(self, body: dict[str, Any]) -> httpx.Response:
        symbol, qty = body["symbol"], Decimal(body["qty"])
        if symbol not in self.prices:
            return self._json(422, {"message": f"asset {symbol} not found"})
        if body["side"] == "sell" and qty > self.positions.get(symbol, (Decimal(0),))[0]:
            return self._json(403, {"message": "insufficient qty available for order"})
        price = Decimal(body["limit_price"]) if body.get("limit_price") else self.prices[symbol]
        if body["side"] == "buy" and price * qty > self.cash - self._reserved():
            return self._json(403, {"message": "insufficient buying power"})
        order = {
            "id": str(uuid.uuid4()),
            "client_order_id": body.get("client_order_id") or str(uuid.uuid4()),
            "symbol": symbol,
            "asset_class": "us_equity",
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
        price = self.prices[order["symbol"]]
        if order["type"] == "stop":
            if price > Decimal(order["stop_price"]):
                return
        elif order["type"] == "limit":
            limit = Decimal(order["limit_price"])
            ok = price <= limit if order["side"] == "buy" else price >= limit
            if not ok:
                return
            price = limit
        qty = Decimal(order["qty"])
        held, avg = self.positions.get(order["symbol"], (Decimal(0), Decimal(0)))
        if order["side"] == "buy":
            self.cash -= price * qty
            new = held + qty
            self.positions[order["symbol"]] = (new, (held * avg + qty * price) / new)
        else:
            self.cash += price * qty
            if held - qty:
                self.positions[order["symbol"]] = (held - qty, avg)
            else:
                self.positions.pop(order["symbol"], None)
        order.update(status="filled", filled_qty=order["qty"], filled_avg_price=str(price))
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
        base = float(self.prices[symbol])
        days = [self.now - timedelta(days=n) for n in range(3, 0, -1)]
        bars = [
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
            for i, d in enumerate(days)
        ]
        token = request.url.params.get("page_token")
        if token is None:  # two pages, to exercise pagination
            return self._json(200, {"bars": bars[:2], "symbol": symbol, "next_page_token": "p2"})
        return self._json(200, {"bars": bars[2:], "symbol": symbol, "next_page_token": None})
