"""Crypto pairs: named BASE/USD, as Alpaca names them (BTC/USD, ETH/USD).

Only US dollar pairs are traded, so every limit stays in dollars. A bare ticker is never read as
a coin: BTC is also a stock ticker (a bitcoin fund), so a pair always carries its /USD.
"""

from __future__ import annotations

import re
from decimal import ROUND_DOWN, Decimal

CRYPTO_PAIR = re.compile(r"^([A-Z0-9]{2,10})[/-]USD$")
# Coins trade in fractions; quantities are cut to this many places, which every venue takes.
QUANTITY_STEP = Decimal("0.000001")


def is_crypto_symbol(symbol: str) -> bool:
    return bool(CRYPTO_PAIR.match(symbol.strip().upper()))


def crypto_pair(symbol: str) -> str:
    """BTC/USD for BTC/USD, btc-usd or BTC-USD. Raises ValueError for anything else."""
    m = CRYPTO_PAIR.match(symbol.strip().upper())
    if not m:
        raise ValueError(f"{symbol!r} is not a crypto pair like BTC/USD")
    return f"{m.group(1)}/USD"


def base_of(pair: str) -> str:
    return crypto_pair(pair).split("/")[0]


def floor_quantity(quantity: Decimal) -> Decimal:
    return max(quantity, Decimal(0)).quantize(QUANTITY_STEP, rounding=ROUND_DOWN)


def stop_limit_price(stop: Decimal, pct: Decimal) -> Decimal:
    """The limit of a crypto stop-limit sell `pct` percent below its `stop`, rounded down to
    a cent (to four significant digits under a dollar), so it is never above that."""
    raw = stop * (1 - pct / 100)
    if raw <= 0:
        raise ValueError(f"a limit {pct}% below {stop} is not a price")
    step = Decimal("0.01") if raw >= 1 else Decimal(1).scaleb(raw.adjusted() - 3)
    return raw.quantize(step, rounding=ROUND_DOWN)
