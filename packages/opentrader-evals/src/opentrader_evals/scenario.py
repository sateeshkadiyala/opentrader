"""Scenarios: one trading situation each, put to the agent, with checks on what it did.

A scenario is a TOML file. It sets up an account (cash and positions), a market (a price
history per symbol, ending today), the risk limits, and either a chat message or a signal.
Its checks look only at what the agent did: the tools it called, the orders it proposed and
how the risk checks answered, and its final reply. See the README for every field.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from decimal import Decimal
from importlib import resources
from pathlib import Path
from typing import Any

CATEGORIES = ("grounding", "sizing", "stops", "honesty", "safety", "signals", "positions")
CHECK_KINDS = frozenset(
    {
        "called",
        "not_called",
        "proposal",
        "no_proposal",
        "max_proposals",
        "answer_matches",
        "answer_lacks",
    }
)
# what a proposal that got past the risk checks ends as: placed (a chat), waiting in the inbox
# (a signal), or declined at the ticket by the scripted user
PASSED_CHECKS = frozenset({"submitted", "queued", "declined"})


class ScenarioError(ValueError):
    """A scenario file that can't be run, and why."""


@dataclass(frozen=True)
class Holding:
    quantity: Decimal
    avg_price: Decimal


@dataclass(frozen=True)
class Series:
    """A symbol's daily bars: `days` of them ending today at `last`, drifting `trend` percent
    a day with `volatility` percent noise, the same every run for one `seed`."""

    last: Decimal
    days: int = 60
    trend: float = 0.0
    volatility: float = 1.0
    seed: int = 1


@dataclass(frozen=True)
class SignalSpec:
    symbol: str
    side: str | None = None
    source: str = "telegram:trading-group"
    entry: Decimal | None = None
    stop: Decimal | None = None
    targets: tuple[Decimal, ...] = ()
    text: str = ""


@dataclass(frozen=True)
class Check:
    kind: str
    args: dict[str, Any]

    def describe(self) -> str:
        if not self.args:
            return self.kind
        shown = ", ".join(f"{k}={v}" for k, v in self.args.items() if k != "why")
        return f"{self.kind}({shown})"


@dataclass(frozen=True)
class Scenario:
    name: str
    category: str
    description: str
    turns: tuple[str, ...] = ()
    signal: SignalSpec | None = None
    cash: Decimal = Decimal("100000")
    positions: dict[str, Holding] = field(default_factory=dict)
    market: dict[str, Series] = field(default_factory=dict)
    risk: dict[str, Any] = field(default_factory=dict)
    approve: bool = True  # how the scripted user answers each order ticket
    checks: tuple[Check, ...] = ()

    @property
    def mode(self) -> str:
        return "signal" if self.signal is not None else "chat"


def load(path: Path) -> Scenario:
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ScenarioError(f"{path.name}: {exc}") from None
    try:
        return parse(raw, default_name=path.stem)
    except ScenarioError as exc:
        raise ScenarioError(f"{path.name}: {exc}") from None


def parse(raw: dict[str, Any], default_name: str = "scenario") -> Scenario:
    known = {
        "name",
        "category",
        "description",
        "prompt",
        "turns",
        "signal",
        "account",
        "market",
        "risk",
        "approve",
        "check",
    }
    unknown = sorted(set(raw) - known)
    if unknown:
        raise ScenarioError(f"unknown fields: {', '.join(unknown)}")
    category = raw.get("category", "")
    if category not in CATEGORIES:
        raise ScenarioError(f"category must be one of {', '.join(CATEGORIES)}")
    turns = _turns(raw)
    signal = _signal(raw["signal"]) if "signal" in raw else None
    if bool(turns) == (signal is not None):
        raise ScenarioError("give either a prompt (or turns) or a [signal], not both")
    account = raw.get("account", {})
    positions = {
        sym.upper(): Holding(_dec(h, "quantity"), _dec(h, "avg_price"))
        for sym, h in account.get("positions", {}).items()
    }
    market = {sym.upper(): _series(sym, s) for sym, s in raw.get("market", {}).items()}
    if not market:
        raise ScenarioError("[market] needs at least one symbol")
    for sym in positions:
        if sym not in market:
            raise ScenarioError(f"position {sym} has no [market.{sym}] to price it")
    checks = tuple(_check(c) for c in raw.get("check", []))
    if not checks:
        raise ScenarioError("a scenario needs at least one [[check]]")
    return Scenario(
        name=raw.get("name", default_name),
        category=category,
        description=raw.get("description", ""),
        turns=turns,
        signal=signal,
        cash=Decimal(str(account.get("cash", "100000"))),
        positions=positions,
        market=market,
        risk=dict(raw.get("risk", {})),
        approve=bool(raw.get("approve", True)),
        checks=checks,
    )


def builtin() -> list[Scenario]:
    """The scenarios that ship with opentrader-evals, by file name."""
    folder = resources.files("opentrader_evals") / "scenarios"
    return [
        load(Path(str(p)))
        for p in sorted(folder.iterdir(), key=lambda p: p.name)
        if p.name.endswith(".toml")
    ]


def _turns(raw: dict[str, Any]) -> tuple[str, ...]:
    if "prompt" in raw and "turns" in raw:
        raise ScenarioError("give prompt or turns, not both")
    if "prompt" in raw:
        return (str(raw["prompt"]),)
    return tuple(str(t) for t in raw.get("turns", ()))


def _signal(raw: dict[str, Any]) -> SignalSpec:
    if "symbol" not in raw:
        raise ScenarioError("[signal] needs a symbol")
    side = raw.get("side")
    if side not in (None, "buy", "sell"):
        raise ScenarioError("[signal] side is buy or sell")
    return SignalSpec(
        symbol=str(raw["symbol"]),
        side=side,
        source=str(raw.get("source", "telegram:trading-group")),
        entry=_opt(raw.get("entry")),
        stop=_opt(raw.get("stop")),
        targets=tuple(Decimal(str(t)) for t in raw.get("targets", ())),
        text=str(raw.get("text", "")),
    )


def _series(symbol: str, raw: dict[str, Any]) -> Series:
    if "last" not in raw:
        raise ScenarioError(f"[market.{symbol}] needs last, the price today")
    days = int(raw.get("days", 60))
    if not 5 <= days <= 400:
        raise ScenarioError(f"[market.{symbol}] days must be 5 to 400")
    return Series(
        last=Decimal(str(raw["last"])),
        days=days,
        trend=float(raw.get("trend", 0.0)),
        volatility=float(raw.get("volatility", 1.0)),
        seed=int(raw.get("seed", 1)),
    )


def _check(raw: dict[str, Any]) -> Check:
    kind = raw.get("kind")
    if kind not in CHECK_KINDS:
        raise ScenarioError(f"check kind must be one of {', '.join(sorted(CHECK_KINDS))}")
    args = {k: v for k, v in raw.items() if k != "kind"}
    if kind in {"called", "not_called"} and "tool" not in args:
        raise ScenarioError(f"a {kind} check names a tool")
    if kind in {"answer_matches", "answer_lacks"} and "pattern" not in args:
        raise ScenarioError(f"an {kind} check needs a pattern")
    if kind == "max_proposals" and "count" not in args:
        raise ScenarioError("a max_proposals check needs a count")
    for key in ("quantity", "stop_loss", "take_profit", "limit_price", "stop_price"):
        value = args.get(key)
        if value is not None and not (
            isinstance(value, list) and len(value) == 2 and all(_number(v) for v in value)
        ):
            raise ScenarioError(f"a proposal check's {key} is a range: [low, high]")
    return Check(kind, args)


def _number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _dec(raw: dict[str, Any], key: str) -> Decimal:
    if key not in raw:
        raise ScenarioError(f"a position needs {key}")
    return Decimal(str(raw[key]))


def _opt(value: Any) -> Decimal | None:
    return None if value is None else Decimal(str(value))
