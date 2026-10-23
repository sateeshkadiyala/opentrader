"""Read tools so the agent can answer "how did my trades do" and how a paper challenge
stands, from the journal."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from ..governance.calendar import MARKET_TZ
from ..tools.registry import Tier, tool
from .challenges import Score, challenges, score
from .results import Summary, Trade, trade_results
from .sqlite import Journal

MAX_TRADES = 20


def _money(value: Decimal | None) -> str | None:
    return None if value is None else str(value.quantize(Decimal("0.01")))


def summary_json(s: Summary) -> dict[str, Any]:
    return {
        "trades": s.trades,
        "wins": s.wins,
        "losses": s.losses,
        "win_rate_pct": None if s.win_rate is None else round(float(s.win_rate), 1),
        "pnl": _money(s.pnl),
        "average_win": _money(s.average_win),
        "average_loss": _money(s.average_loss),
        "profit_factor": None if s.profit_factor is None else round(float(s.profit_factor), 2),
        "average_r": None if s.average_r is None else round(float(s.average_r), 2),
        "trades_with_a_stop": s.with_stop,
    }


def trade_json(t: Trade) -> dict[str, Any]:
    return {
        "symbol": t.symbol,
        "account": t.account_ref,
        "quantity": str(t.quantity.normalize()),
        "entry": str(t.entry_price),
        "exit": str(t.exit_price),
        "pnl": _money(t.pnl),
        "r": None if t.r_multiple is None else round(float(t.r_multiple), 2),
        "exit_by": t.exit,
        "opened": t.opened_at.date().isoformat(),
        "closed": t.closed_at.date().isoformat(),
        "playbook": t.playbook,
    }


def results_tools(
    journal: Journal, clock: Callable[[], datetime] = lambda: datetime.now(UTC)
) -> list[Callable[..., Any]]:
    @tool(Tier.READ)
    def get_trade_results(days: int = 30, playbook: str | None = None) -> dict:
        """Closed trades from the journal with win rate, P&L and average R, overall and by
        playbook, plus the most recent trades and the lots still open.

        Args:
            days: How far back to look, in days.
            playbook: Only trades opened under this playbook.
        """
        if days <= 0:
            raise ValueError("days must be positive")
        results = trade_results(journal, since=clock() - timedelta(days=days), playbook=playbook)
        out: dict[str, Any] = {
            "days": days,
            "summary": summary_json(results.summary),
            "by_playbook": {
                name or "none": summary_json(s) for name, s in results.by_playbook().items()
            },
            "recent_trades": [trade_json(t) for t in results.trades[-MAX_TRADES:]],
            "open_lots": [
                {
                    "symbol": lot.symbol,
                    "quantity": str(lot.quantity.normalize()),
                    "price": str(lot.price),
                    "since": lot.opened_at.date().isoformat(),
                }
                for lot in results.open_lots
            ],
            "sells_without_a_recorded_buy": results.unmatched_sells,
        }
        desks = results.by_desk()
        if any(name is not None for name in desks):
            out["by_desk"] = {name or "none": summary_json(s) for name, s in desks.items()}
        return out

    @tool(Tier.READ)
    def get_challenge() -> dict:
        """The paper challenge running now, if any: its goal and rules, and how it stands
        (return, max drawdown, rule breaks). Keep to its rules when proposing trades on
        that account; a broken rule fails it at once.
        """
        now = clock()
        every = challenges(journal)
        running = [c for c in every if not c.over(now)]
        if not running:
            last = every[-1] if every else None
            return {
                "running": None,
                "last": None
                if last is None
                else {"name": last.name, "result": score(journal, last, now).state},
            }
        return {"running": [_challenge_json(score(journal, c, now)) for c in running]}

    return [get_trade_results, get_challenge]


def _challenge_json(s: Score) -> dict[str, Any]:
    c = s.challenge
    return {
        "name": c.name,
        "account": c.account_ref,
        "state": s.state,
        "ends": c.ends_at.astimezone(MARKET_TZ).date().isoformat(),
        "rules": c.rules(MARKET_TZ),
        "starting_equity": _money(c.starting_equity),
        "equity": _money(s.equity),
        "return_pct": round(float(s.return_pct), 2),
        "goal_pct": float(c.goal_pct),
        "max_drawdown_pct": round(float(s.max_drawdown_pct), 2),
        "max_drawdown_limit_pct": None if c.max_drawdown_pct is None else float(c.max_drawdown_pct),
        "max_risk_per_trade_pct": None if c.max_risk_pct is None else float(c.max_risk_pct),
        "stop_loss_required": c.require_stop,
        "playbook": c.playbook,
        "rule_breaks": list(s.breaks),
        "closed_trades": summary_json(s.trades),
    }
