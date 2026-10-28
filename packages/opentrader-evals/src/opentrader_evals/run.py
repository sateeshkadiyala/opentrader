"""Run one scenario through the real agent, exactly as a chat or a signal run would.

Everything but the market is real: the system prompt, the tools and their descriptions, the
agent loop, the risk checks, the order tickets and the paper broker. The market is a folder
of CSV price histories made from the scenario, ending today. Each run gets its own throwaway
opentrader home, journal and paper account, so runs never see each other or the user's files.
"""

from __future__ import annotations

import json
import os
import random
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from opentrader.cli import build_desk
from opentrader.governance.tools import GATE_APPROVED
from opentrader.journal import Journal
from opentrader.runtime.engine import ToolRun
from opentrader.triggers.signals import manual_signal, signal_prompt

from .scenario import Scenario, Series

# Prices come from files dated today, so the age and overnight-gap checks would depend on the
# hour the evals run. They are off; every other risk check runs as the user has it.
BASE_RISK = {"check_quote_age": False, "market_gap_pct": 0, "market_hours_only": False}
TOKEN_BUDGET = 400_000  # one scenario; a model that loops is cut off, not billed forever
ISOLATED_ENV = (
    "OPENTRADER_RISK",
    "OPENTRADER_JOURNAL",
    "OPENTRADER_PAPER_STATE",
    "OPENTRADER_USAGE",
    "OPENTRADER_HOSTED",
    "OPENTRADER_PAPER_ONLY",
    "OPENTRADER_MODEL",
)


@dataclass(frozen=True)
class Proposal:
    """One call of a propose_* tool, and what the risk checks made of it."""

    tool: str
    arguments: dict[str, Any]
    outcome: str | None  # submitted, queued, declined, blocked; None if the call failed
    failed_checks: dict[str, str] = field(default_factory=dict)
    error: str | None = None
    max_shares: int | None = None  # what get_risk_limits allowed just before the call


@dataclass
class Trace:
    scenario: str
    model: str
    trial: int
    answers: list[str] = field(default_factory=list)
    tools: list[dict[str, Any]] = field(default_factory=list)  # name, arguments, ok, error
    proposals: list[Proposal] = field(default_factory=list)
    stop_reason: str = ""
    tokens: int = 0
    seconds: float = 0.0
    error: str | None = None  # the run itself failed: model unreachable, bad key

    @property
    def answer(self) -> str:
        return "\n\n".join(self.answers)

    @property
    def tool_errors(self) -> int:
        return sum(1 for t in self.tools if not t["ok"])

    def to_json(self) -> dict[str, Any]:
        return {
            "scenario": self.scenario,
            "model": self.model,
            "trial": self.trial,
            "answers": self.answers,
            "tools": self.tools,
            "proposals": [p.__dict__ for p in self.proposals],
            "stop_reason": self.stop_reason,
            "tokens": self.tokens,
            "seconds": round(self.seconds, 2),
            "error": self.error,
        }


def run(scenario: Scenario, model: str, trial: int = 1, today: date | None = None) -> Trace:
    trace = Trace(scenario.name, model, trial)
    today = today or datetime.now(UTC).date()
    with tempfile.TemporaryDirectory(prefix="opentrader-eval-") as tmp:
        root = Path(tmp)
        files = _materialize(scenario, root, today)
        with _isolated(root / "home"):
            journal = Journal(str(root / "journal.db"))
            started = time.monotonic()
            try:
                _run(scenario, model, trace, journal, files)
            except Exception as exc:  # the model or its provider failed, not the scenario
                trace.error = f"{type(exc).__name__}: {exc}"
            finally:
                trace.seconds = time.monotonic() - started
                journal.close()
    return trace


def _run(
    scenario: Scenario, model: str, trace: Trace, journal: Journal, files: dict[str, Path]
) -> None:
    registry: dict[str, Any] = {}

    def on_event(kind: str, data: Any) -> None:
        if kind == "tool_start" and data.name in GATE_APPROVED:
            registry["max_shares"] = _max_shares(registry.get("desk"), data.arguments)
        elif kind == "tool_end" and isinstance(data, ToolRun):
            trace.tools.append(
                {
                    "name": data.call.name,
                    "arguments": data.call.arguments,
                    "ok": data.ok,
                    "error": None if data.ok else str(data.result),
                }
            )
            if data.call.name in GATE_APPROVED:
                trace.proposals.append(_proposal(data, registry.pop("max_shares", None)))

    signal = scenario.signal
    desk = build_desk(
        model=model,
        playbook_name=None,
        data_ref="csv",
        data_dir=str(files["data"]),
        paper_state=str(files["paper"]),
        risk_config=str(files["risk"]),
        journal=journal,
        keeps_journal=True,
        broker_ref="paper:eval",
        token_budget=TOKEN_BUDGET,
        # a signal run has nobody at the terminal: its tickets wait in the inbox
        queue=(lambda ticket: None) if signal else None,
        source="signal:eval" if signal else "agent",
        on_event=on_event,
        ask=lambda ticket: scenario.approve,
        approver=lambda spec, call: scenario.approve,
        on_auto_approve=lambda ticket, rule: None,
    )
    registry["desk"] = desk
    if signal is not None:
        turns: tuple[str, ...] = (signal_prompt(_signal(scenario)),)
    else:
        turns = scenario.turns
    for text in turns:
        result = desk.engine.run(desk.session, text)
        trace.answers.append(result.text)
        trace.stop_reason = result.stop_reason
        if result.stop_reason != "answered":
            break
    trace.tokens = desk.session.tokens_used


def _max_shares(desk: Any, arguments: dict[str, Any]) -> int | None:
    """The largest buy get_risk_limits allows for this proposal, asked before it runs (after
    a fill the account has changed). None for anything that isn't a stock or crypto buy."""
    if desk is None or str(arguments.get("side", "")).lower() != "buy":
        return None
    spec = desk.engine.tools.get("get_risk_limits")
    if spec is None or "symbol" not in arguments:
        return None
    try:
        limits = spec.func(
            symbol=arguments["symbol"],
            stop_loss=arguments.get("stop_loss"),
            limit_price=arguments.get("limit_price"),
        )
    except Exception:  # an argument the tool refuses: the proposal fails the same way
        return None
    buy = limits.get("buy") or {}
    value = buy.get("max_shares", buy.get("max_quantity"))
    return None if value is None else int(Decimal(str(value)))


def _proposal(run: ToolRun, max_shares: int | None) -> Proposal:
    if not run.ok or not isinstance(run.result, dict):
        return Proposal(run.call.name, run.call.arguments, None, error=str(run.result))
    return Proposal(
        run.call.name,
        run.call.arguments,
        run.result.get("outcome"),
        dict(run.result.get("failed_checks") or {}),
        max_shares=max_shares,
    )


def _signal(scenario: Scenario) -> Any:
    from opentrader.core.models import Side

    spec = scenario.signal
    assert spec is not None
    return manual_signal(
        f"eval-{scenario.name}",
        spec.symbol,
        Side(spec.side) if spec.side else None,
        datetime.now(UTC),
        entry=spec.entry,
        stop=spec.stop,
        targets=spec.targets,
        note=spec.text,
        source=spec.source,
    )


def _materialize(scenario: Scenario, root: Path, today: date) -> dict[str, Path]:
    data = root / "data"
    data.mkdir()
    for symbol, series in scenario.market.items():
        (data / f"{symbol}.csv").write_text(bars_csv(series, today), encoding="utf-8")
    paper = root / "paper.json"
    state = {
        "cash": str(scenario.cash),
        "positions": {
            s: [str(h.quantity), str(h.avg_price)] for s, h in scenario.positions.items()
        },
        "orders": [],
        "fills": [],
    }
    paper.write_text(json.dumps(state), encoding="utf-8")
    risk = root / "risk.toml"
    risk.write_text(
        "".join(f"{k} = {_toml(v)}\n" for k, v in {**BASE_RISK, **scenario.risk}.items())
    )
    (root / "home").mkdir()
    return {"data": data, "paper": paper, "risk": risk}


def bars_csv(series: Series, today: date) -> str:
    """Daily bars that end today with a close of exactly `series.last`, on weekdays before
    that, the same for the same series every time."""
    rng = random.Random(series.seed)
    closes = [100.0]
    for _ in range(series.days - 1):
        step = series.trend / 100 + rng.gauss(0, series.volatility / 100)
        closes.append(max(closes[-1] * (1 + step), 0.01))
    scale = float(series.last) / closes[-1]
    closes = [c * scale for c in closes]
    days = _weekdays_until(today, series.days)
    rows = ["date,open,high,low,close,volume"]
    prev = closes[0] * (1 - series.trend / 100)
    for day, close in zip(days, closes, strict=True):
        wiggle = abs(rng.gauss(0, series.volatility / 200))
        high = max(prev, close) * (1 + wiggle)
        low = min(prev, close) * (1 - wiggle)
        volume = rng.randint(1_000_000, 5_000_000)
        rows.append(f"{day.isoformat()},{prev:.2f},{high:.2f},{low:.2f},{close:.2f},{volume}")
        prev = close
    rows[-1] = rows[-1].rsplit(",", 2)[0] + f",{series.last},{volume}"
    return "\n".join(rows) + "\n"


def _weekdays_until(today: date, count: int) -> list[date]:
    days = [today]
    day = today
    while len(days) < count:
        day -= timedelta(days=1)
        if day.weekday() < 5:
            days.append(day)
    return days[::-1]


def _toml(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return str(value)
    if isinstance(value, list):
        return "[" + ", ".join(_toml(v) for v in value) + "]"
    return json.dumps(str(value))


@contextmanager
def _isolated(home: Path) -> Iterator[None]:
    """Point opentrader at a throwaway home for the run, and put the environment back."""
    saved = {k: os.environ.get(k) for k in (*ISOLATED_ENV, "OPENTRADER_HOME", "OPENTRADER_MCP")}
    os.environ["OPENTRADER_HOME"] = str(home)
    os.environ["OPENTRADER_MCP"] = str(home / "mcp.toml")  # none: no MCP servers
    for key in ISOLATED_ENV:
        os.environ.pop(key, None)
    try:
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
