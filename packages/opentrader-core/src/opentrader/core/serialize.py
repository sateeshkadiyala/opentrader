"""Rebuild domain objects from the JSON that `to_jsonable` writes (journal rows, saved state)."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from .models import (
    AssetClass,
    Fill,
    Instrument,
    OptionDetails,
    OptionLeg,
    OptionRight,
    Order,
    OrderIntent,
    OrderStatus,
    OrderType,
    Side,
    TimeInForce,
)


def _dec(value: Any) -> Decimal | None:
    return None if value is None else Decimal(str(value))


def _when(value: str | None) -> datetime | None:
    return None if value is None else datetime.fromisoformat(value)


def instrument_from_json(d: dict[str, Any]) -> Instrument:
    opt = d.get("option")
    option = None
    if opt:
        option = OptionDetails(
            opt["underlying"],
            datetime.fromisoformat(opt["expiry"]),
            Decimal(opt["strike"]),
            OptionRight(opt["right"]),
            int(opt.get("multiplier", 100)),
        )
    return Instrument(
        d["symbol"],
        AssetClass(d.get("asset_class", "equity")),
        d.get("exchange"),
        d.get("currency", "USD"),
        option,
    )


def intent_from_json(i: dict[str, Any]) -> OrderIntent:
    return OrderIntent(
        i["account_ref"],
        instrument_from_json(i["instrument"]),
        Side(i["side"]),
        Decimal(i["quantity"]),
        OrderType(i["order_type"]),
        limit_price=_dec(i.get("limit_price")),
        stop_price=_dec(i.get("stop_price")),
        time_in_force=TimeInForce(i.get("time_in_force", "day")),
        rationale=i.get("rationale", ""),
        source=i.get("source", "agent"),
        stop_loss=_dec(i.get("stop_loss")),
        take_profit=_dec(i.get("take_profit")),
        legs=tuple(
            OptionLeg(instrument_from_json(leg["instrument"]), Side(leg["side"]), int(leg["ratio"]))
            for leg in i.get("legs") or ()  # journals from before spreads have none
        ),
    )


def order_from_json(d: dict[str, Any]) -> Order:
    return Order(
        d["order_id"],
        intent_from_json(d["intent"]),
        OrderStatus(d["status"]),
        Decimal(d.get("filled_quantity", "0")),
        _dec(d.get("avg_fill_price")),
        _when(d.get("submitted_at")),
        d.get("broker_payload") or {},
        d.get("parent_id"),
        tuple(Decimal(str(p)) for p in d.get("leg_prices") or ()),
        _when(d.get("filled_at")),
    )


def fill_from_json(d: dict[str, Any]) -> Fill:
    return Fill(
        d["order_id"],
        instrument_from_json(d["instrument"]),
        Side(d["side"]),
        Decimal(d["quantity"]),
        Decimal(d["price"]),
        datetime.fromisoformat(d["ts"]),
        Decimal(d.get("fee", "0")),
    )
