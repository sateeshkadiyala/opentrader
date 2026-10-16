"""Built-in analysis tools that need no connector."""

from __future__ import annotations

import math
from decimal import Decimal

from .registry import Tier, tool


def _number(name: str, value: float) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError(f"{name} must be a number")
    if not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number")
    return Decimal(str(value))  # exact decimal math: 1.1 - 1.0 is 0.1, not 0.10000000000000009


@tool(Tier.ANALYZE)
def position_size(account_equity: float, risk_percent: float, entry: float, stop: float) -> dict:
    """Size a position so that hitting the stop loses a fixed share of the account.

    Args:
        account_equity: Account value in the account currency.
        risk_percent: Percent of equity to risk on this trade, for example 1 for 1%.
        entry: Planned entry price.
        stop: Stop-loss price.
    """
    equity, pct = _number("account_equity", account_equity), _number("risk_percent", risk_percent)
    entry_d, stop_d = _number("entry", entry), _number("stop", stop)
    if equity <= 0 or pct <= 0:
        raise ValueError("account_equity and risk_percent must be positive")
    if entry_d <= 0 or stop_d <= 0:
        raise ValueError("entry and stop must be positive prices")
    per_share = abs(entry_d - stop_d)
    if per_share == 0:
        raise ValueError("entry and stop must differ")
    risk_amount = equity * pct / 100
    shares = int(risk_amount // per_share)
    return {
        "shares": shares,
        "risk_amount": float(round(risk_amount, 2)),
        "risk_per_share": float(round(per_share, 4)),
        "position_value": float(round(shares * entry_d, 2)),
        "side": "long" if stop_d < entry_d else "short",
    }


@tool(Tier.ANALYZE)
def risk_reward(entry: float, stop: float, target: float) -> dict:
    """Compute the reward-to-risk ratio of a trade plan.

    Args:
        entry: Planned entry price.
        stop: Stop-loss price.
        target: Profit target price.
    """
    entry_d, stop_d, target_d = (
        _number("entry", entry),
        _number("stop", stop),
        _number("target", target),
    )
    risk = abs(entry_d - stop_d)
    if risk == 0:
        raise ValueError("entry and stop must differ")
    long = stop_d < entry_d
    if target_d == entry_d or (target_d > entry_d) != long:
        raise ValueError("target must be on the profit side of the entry")
    ratio = abs(target_d - entry_d) / risk
    return {"ratio": float(round(ratio, 2)), "side": "long" if long else "short"}


BUILTIN_TOOLS = [position_size, risk_reward]
