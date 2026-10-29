"""A small in-memory Schwab, served through httpx.MockTransport, for tests and offline demos.

It signs in (any app key; the code `good@` works once), refreshes tokens, and answers the
Trader API calls the adapter makes. Market orders fill at the price; limit orders fill when
marketable and otherwise work; sell stops fill once the price falls to the stop. A TRIGGER
order's exits wait (AWAITING_PARENT_ORDER) until it fills, and when one leg of an OCO fills the
other is canceled. Resting orders are re-checked whenever orders are listed. Set `prices` to
move the market.
"""

from __future__ import annotations

import itertools
import json
import secrets
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from urllib.parse import parse_qs

import httpx

DONE = {"FILLED", "CANCELED", "REJECTED", "EXPIRED", "REPLACED"}


class FakeSchwab:
    def __init__(
        self,
        cash: Decimal = Decimal("100000"),
        accounts: tuple[str, ...] = ("12345678",),
        account_type: str = "MARGIN",
        **prices: float,
    ) -> None:
        self.cash = cash
        self.accounts = {n: f"HASH{n[-4:]}{i}" for i, n in enumerate(accounts)}
        self.account_type = account_type
        self.prices = {s: Decimal(str(p)) for s, p in (prices or {"AAPL": 100}).items()}
        self.positions: dict[str, tuple[Decimal, Decimal]] = {}  # symbol -> (qty, avg)
        self.orders: list[dict[str, Any]] = []
        self.tokens: set[str] = set()
        self.refresh_tokens: set[str] = set()
        self.codes = {"good@"}
        self.posted: list[dict[str, Any]] = []  # order specs as sent
        self.token_calls: list[dict[str, str]] = []
        self.fail_order_reads = 0  # the next n reads of a single order answer 503
        self._ids = itertools.count(1001)
        self.transport = httpx.MockTransport(self._handle)

    # -- HTTP ----------------------------------------------------------------------------
    def _handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v1/oauth/token":
            return self._token(request)
        auth = request.headers.get("Authorization", "")
        if not auth.startswith("Bearer ") or auth[7:] not in self.tokens:
            return httpx.Response(401, json={"message": "Unauthorized"})
        q = {k: v[0] for k, v in parse_qs(request.url.query.decode()).items()}
        if path == "/marketdata/v1/quotes":
            return self._quotes(q["symbols"])
        if path == "/marketdata/v1/pricehistory":
            return self._history(q)
        if path == "/trader/v1/accounts/accountNumbers":
            return httpx.Response(
                200, json=[{"accountNumber": n, "hashValue": h} for n, h in self.accounts.items()]
            )
        parts = path.strip("/").split("/")  # trader v1 accounts HASH [orders [ID]]
        if len(parts) < 4 or parts[3] not in self.accounts.values():
            return httpx.Response(404, json={"message": "Not found"})
        number = next(n for n, h in self.accounts.items() if h == parts[3])
        if len(parts) == 4:
            return httpx.Response(
                200, json=self._account(number, "positions" in q.get("fields", ""))
            )
        if parts[4] != "orders":
            return httpx.Response(404, json={"message": "Not found"})
        if len(parts) == 5 and request.method == "GET":
            self._work()
            return httpx.Response(200, json=[self._view(o) for o in self.orders if not o["_child"]])
        if len(parts) == 5 and request.method == "POST":
            return self._place(json.loads(request.content), parts[3])
        found = self._find(parts[5])
        if found is None:
            return httpx.Response(404, json={"message": "Order not found"})
        if request.method == "DELETE":
            if found["status"] in DONE:
                return httpx.Response(400, json={"message": "Order cannot be canceled"})
            self._cancel(found)
            return httpx.Response(200)
        if self.fail_order_reads:
            self.fail_order_reads -= 1
            return httpx.Response(503, json={"message": "Service Unavailable"})
        self._work()
        return httpx.Response(200, json=self._view(found))

    def _token(self, request: httpx.Request) -> httpx.Response:
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        self.token_calls.append(form)
        if not request.headers.get("Authorization", "").startswith("Basic "):
            return httpx.Response(401, json={"error": "invalid_client"})
        if form.get("grant_type") == "authorization_code":
            if form.get("code") not in self.codes:
                return httpx.Response(400, json={"error": "invalid_grant"})
            self.codes.discard(form["code"])
        elif form.get("grant_type") == "refresh_token":
            if form.get("refresh_token") not in self.refresh_tokens:
                return httpx.Response(400, json={"error": "invalid_grant"})
        else:
            return httpx.Response(400, json={"error": "unsupported_grant_type"})
        access, refresh = "at-" + secrets.token_hex(6), "rt-" + secrets.token_hex(6)
        self.tokens.add(access)
        self.refresh_tokens.add(refresh)
        return httpx.Response(
            200,
            json={"access_token": access, "refresh_token": refresh, "expires_in": 1800},
        )

    # -- account ---------------------------------------------------------------------------
    def _equity(self) -> Decimal:
        return self.cash + sum(
            (self.prices[s] * q for s, (q, _) in self.positions.items()), Decimal(0)
        )

    def _account(self, number: str, positions: bool) -> dict[str, Any]:
        power = self.cash - self._reserved()
        balances = {
            "cashBalance": float(self.cash),
            "liquidationValue": float(self._equity()),
            "buyingPower": float(power * 2),
            "cashAvailableForTrading": float(power),
        }
        body: dict[str, Any] = {
            "type": self.account_type,
            "accountNumber": number,
            "currentBalances": balances,
        }
        if positions:
            body["positions"] = [
                {
                    "longQuantity": float(q) if q > 0 else 0.0,
                    "shortQuantity": float(-q) if q < 0 else 0.0,
                    "averagePrice": float(avg),
                    "marketValue": float(self.prices[s] * q),
                    "instrument": {"symbol": s, "assetType": "EQUITY"},
                }
                for s, (q, avg) in sorted(self.positions.items())
            ]
        return {"securitiesAccount": body}

    def _quotes(self, symbols: str) -> httpx.Response:
        now = int(datetime.now(UTC).timestamp() * 1000)
        out = {}
        for s in symbols.split(","):
            if s in self.prices:
                p = float(self.prices[s])
                out[s] = {
                    "symbol": s,
                    "quote": {
                        "bidPrice": p - 0.01,
                        "askPrice": p + 0.01,
                        "lastPrice": p,
                        "quoteTime": now,
                        "tradeTime": now,
                    },
                }
        return httpx.Response(200, json=out)

    def _history(self, q: dict[str, str]) -> httpx.Response:
        symbol = q.get("symbol", "")
        if symbol not in self.prices:
            return httpx.Response(400, json={"errors": [{"detail": "Invalid symbol"}]})
        p = float(self.prices[symbol])
        start, end = int(q["startDate"]), int(q["endDate"])
        minutes = int(q.get("frequency", 1)) if q.get("frequencyType") == "minute" else 1440
        step = minutes * 60_000
        candles = [
            {"open": p, "high": p + 1, "low": p - 1, "close": p, "volume": 1000, "datetime": t}
            for t in range(start - start % step, end, step)
        ][:500]
        return httpx.Response(
            200, json={"symbol": symbol, "candles": candles, "empty": not candles}
        )

    # -- orders ----------------------------------------------------------------------------
    def _place(self, spec: dict[str, Any], account_hash: str) -> httpx.Response:
        self.posted.append(spec)
        leg = spec["orderLegCollection"][0]
        symbol, qty = leg["instrument"]["symbol"], Decimal(str(leg["quantity"]))
        if symbol not in self.prices:
            return httpx.Response(400, json={"message": f"Symbol {symbol} is not valid"})
        if leg["instruction"] == "BUY":
            price = Decimal(spec.get("price") or self.prices[symbol])
            if price * qty > self.cash - self._reserved():
                return httpx.Response(400, json={"message": "Insufficient buying power"})
        else:
            held = self.positions.get(symbol, (Decimal(0), Decimal(0)))[0]
            if qty > held:
                return httpx.Response(400, json={"message": "No position to sell"})
        order = self._add(spec, parent=None)
        location = (
            f"https://api.schwabapi.com/trader/v1/accounts/{account_hash}/orders/{order['orderId']}"
        )
        self._try_fill(order)
        return httpx.Response(201, headers={"Location": location})

    def _add(
        self, spec: dict[str, Any], parent: dict[str, Any] | None, oco: bool = False
    ) -> dict[str, Any]:
        if spec.get("orderStrategyType") == "OCO":
            group: dict[str, Any] = {
                "orderStrategyType": "OCO",
                "orderId": next(self._ids),
                "_child": True,
            }
            group["_legs"] = [self._add(c, parent, oco=True) for c in spec["childOrderStrategies"]]
            for leg in group["_legs"]:
                leg["_oco"] = group
            if parent is not None:
                parent["_children"].append(group)
            return group
        leg = spec["orderLegCollection"][0]
        order = {
            "orderId": next(self._ids),
            "orderType": spec["orderType"],
            "duration": spec["duration"],
            "orderStrategyType": spec["orderStrategyType"],
            "price": spec.get("price"),
            "stopPrice": spec.get("stopPrice"),
            "quantity": leg["quantity"],
            "filledQuantity": 0.0,
            "status": "AWAITING_PARENT_ORDER" if parent is not None else "WORKING",
            "enteredTime": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S+0000"),
            "orderLegCollection": [leg],
            "_child": parent is not None,
            "_children": [],
            "_parent": parent,
            "_fills": [],
        }
        if parent is not None and not oco:
            parent["_children"].append(order)
        self.orders.append(order)
        for child in spec.get("childOrderStrategies") or []:
            self._add(child, order)
        return order

    def _view(self, order: dict[str, Any]) -> dict[str, Any]:
        if order.get("orderStrategyType") == "OCO" and "_legs" in order:
            return {
                "orderStrategyType": "OCO",
                "orderId": order["orderId"],
                "childOrderStrategies": [self._view(leg) for leg in order["_legs"]],
            }
        out = {k: v for k, v in order.items() if not k.startswith("_") and v is not None}
        if order["_fills"]:
            out["orderActivityCollection"] = [
                {
                    "activityType": "EXECUTION",
                    "executionLegs": [{"price": float(p), "quantity": float(q)}],
                }
                for q, p in order["_fills"]
            ]
        if order["_children"]:
            out["childOrderStrategies"] = [self._view(c) for c in order["_children"]]
        return out

    def _find(self, order_id: str) -> dict[str, Any] | None:
        return next(
            (o for o in self.orders if str(o["orderId"]) == order_id and "_legs" not in o), None
        )

    def _reserved(self) -> Decimal:
        return sum(
            (
                Decimal(o["price"]) * Decimal(str(o["quantity"]))
                for o in self.orders
                if o["orderType"] == "LIMIT"
                and o["orderLegCollection"][0]["instruction"] == "BUY"
                and o["status"] == "WORKING"
            ),
            Decimal(0),
        )

    def _cancel(self, order: dict[str, Any]) -> None:
        order["status"] = "CANCELED"
        for child in self._descendants(order):
            if child["status"] not in DONE:
                child["status"] = "CANCELED"

    def _descendants(self, order: dict[str, Any]) -> list[dict[str, Any]]:
        out = []
        for c in order["_children"]:
            for leg in c.get("_legs", [c]):
                out.append(leg)
                out.extend(self._descendants(leg))
        return out

    def _try_fill(self, order: dict[str, Any]) -> None:
        if order["status"] != "WORKING":
            return
        leg = order["orderLegCollection"][0]
        symbol, buy = leg["instrument"]["symbol"], leg["instruction"] == "BUY"
        if symbol not in self.prices:
            return
        price = self.prices[symbol]
        if order["orderType"] == "STOP":
            stop = Decimal(order["stopPrice"])
            if (price < stop) if buy else (price > stop):
                return
        elif order["orderType"] == "LIMIT":
            limit = Decimal(order["price"])
            if not (price <= limit if buy else price >= limit):
                return
            price = limit
        qty = Decimal(str(order["quantity"]))
        held, avg = self.positions.get(symbol, (Decimal(0), Decimal(0)))
        change = qty if buy else -qty
        self.cash -= change * price
        new = held + change
        if not new:
            self.positions.pop(symbol, None)
        elif held == 0 or (held > 0) == (change > 0):
            self.positions[symbol] = (new, (abs(held) * avg + qty * price) / abs(new))
        else:
            self.positions[symbol] = (new, avg)
        order["filledQuantity"] = float(qty)
        order["_fills"].append((qty, price))
        order["status"] = "FILLED"
        for child in order["_children"]:  # the buy filled: its exits go live
            for leg_order in child.get("_legs", [child]):
                if leg_order["status"] == "AWAITING_PARENT_ORDER":
                    leg_order["status"] = "WORKING"
        group = order.get("_oco")
        if group is not None:  # one leg filled: cancel the other
            for other in group["_legs"]:
                if other is not order and other["status"] not in DONE:
                    other["status"] = "CANCELED"

    def _work(self) -> None:
        for o in list(self.orders):
            if o.get("status") == "WORKING":
                self._try_fill(o)
