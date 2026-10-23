"""Paper challenges: a goal on a paper account, scored from the journal.

A challenge sets a goal ("+5% in 30 days") and the rules to reach it by: the most the account
may fall from its high (max drawdown), the most one trade may risk (as a share of the
starting equity), whether every buy needs a stop-loss, and optionally the one playbook to
trade with. It is recorded as a `challenge_started` event with the account's equity at the
start, and `challenge_ended` when it is stopped early.

Scoring reads only the journal, so it needs no broker: trades opened during the challenge
(first in, first out, as `trade_results` matches them), the buys made during it for the rules,
and equity from the start, each closed trade and the daily snapshots, plus the account's
equity now when the caller has it. Positions held before the challenge don't count.

The outcome: a rule broken or the drawdown limit passed fails it at once, as a funded-trader
challenge would; otherwise it passes when the window ends with the goal reached, and misses
when it ends without. Challenges are for paper accounts only: callers refuse a live one.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from decimal import Decimal
from typing import Any

from .results import ZERO, Summary, Trade, summarize, trade_results
from .sqlite import Journal

NAME_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789-_")
MAX_DAYS = 366


@dataclass(frozen=True)
class Challenge:
    name: str
    account_ref: str
    started_at: datetime
    ends_at: datetime
    starting_equity: Decimal
    goal_pct: Decimal
    max_drawdown_pct: Decimal | None = None
    max_risk_pct: Decimal | None = None  # of the starting equity, per trade
    require_stop: bool = True
    playbook: str | None = None
    stopped_at: datetime | None = None

    @property
    def end(self) -> datetime:
        return min(self.stopped_at, self.ends_at) if self.stopped_at else self.ends_at

    def over(self, now: datetime) -> bool:
        return now >= self.end

    def rules(self, tz: tzinfo = UTC) -> list[str]:
        """The rules in words, for the CLI and the UI, with the end date's day in `tz`."""
        ends = self.ends_at.astimezone(tz)
        out = [f"reach +{self.goal_pct.normalize():f}% by {ends:%b} {ends.day}"]
        if self.max_drawdown_pct is not None:
            out.append(f"never fall more than {self.max_drawdown_pct.normalize():f}% from the high")
        if self.max_risk_pct is not None:
            out.append(f"risk at most {self.max_risk_pct.normalize():f}% on a trade")
        if self.require_stop:
            out.append("every buy has a stop-loss")
        if self.playbook:
            out.append(f"trade only with the {self.playbook} playbook")
        return out


@dataclass(frozen=True)
class Score:
    challenge: Challenge
    equity: Decimal
    return_pct: Decimal
    max_drawdown_pct: Decimal
    trades: Summary
    breaks: tuple[str, ...] = ()
    state: str = "running"  # running, passed, failed, missed
    why: str = ""  # what failed it, or "" otherwise

    @property
    def goal_reached(self) -> bool:
        return self.return_pct >= self.challenge.goal_pct

    @property
    def progress(self) -> Decimal:
        """How far to the goal, 0 to 100."""
        goal = self.challenge.goal_pct
        if goal <= 0:
            return Decimal(100)
        return max(ZERO, min(Decimal(100), self.return_pct / goal * 100))


def parse_name(name: str) -> str:
    """A challenge's name: lower-case letters, digits, - and _, as in a file name."""
    name = name.strip().lower()
    if not name or len(name) > 40 or not set(name) <= NAME_CHARS:
        raise ValueError("a name is 1 to 40 letters, digits, - or _, such as october-swing")
    return name


def start_challenge(
    journal: Journal,
    *,
    name: str,
    account_ref: str,
    starting_equity: Decimal,
    days: int,
    goal_pct: Decimal,
    max_drawdown_pct: Decimal | None = None,
    max_risk_pct: Decimal | None = None,
    require_stop: bool = True,
    playbook: str | None = None,
    now: datetime,
) -> Challenge:
    """Record a new challenge. Raises ValueError for a bad setting, a name already used or an
    account that already has one running."""
    name = parse_name(name)
    if not 1 <= days <= MAX_DAYS:
        raise ValueError(f"days must be 1 to {MAX_DAYS}")
    if not (goal_pct.is_finite() and goal_pct > 0):
        raise ValueError("the goal must be a gain above 0%")
    for label, pct in (("max drawdown", max_drawdown_pct), ("max risk", max_risk_pct)):
        if pct is not None and not (pct.is_finite() and 0 < pct <= 100):
            raise ValueError(f"{label} must be above 0% and at most 100%")
    if not starting_equity > 0:
        raise ValueError("the account has no equity to start from")
    for c in challenges(journal):
        if c.name == name:
            raise ValueError(f"there's already a challenge called {name}")
        if c.account_ref == account_ref and not c.over(now):
            raise ValueError(f"{account_ref} already has a challenge running: {c.name}")
    payload: dict[str, Any] = {
        "name": name,
        "ends_at": (now + timedelta(days=days)).isoformat(),
        "starting_equity": str(starting_equity),
        "goal_pct": str(goal_pct),
        "max_drawdown_pct": _opt(max_drawdown_pct),
        "max_risk_pct": _opt(max_risk_pct),
        "require_stop": require_stop,
        "playbook": playbook,
    }
    journal.record("challenge_started", payload, account_ref=account_ref)
    return next(c for c in challenges(journal) if c.name == name)


def stop_challenge(journal: Journal, name: str, now: datetime) -> Challenge:
    """End a running challenge early; it is scored as it stands."""
    name = parse_name(name)
    found = next((c for c in challenges(journal) if c.name == name), None)
    if found is None:
        raise ValueError(f"no challenge called {name}")
    if found.over(now):
        raise ValueError(f"{name} is already over")
    journal.record("challenge_ended", {"name": name}, account_ref=found.account_ref)
    return next(c for c in challenges(journal) if c.name == name)


def challenges(journal: Journal) -> list[Challenge]:
    """Every challenge, oldest first."""
    stopped = {str(e.payload.get("name")): e.ts for e in journal.events(kind="challenge_ended")}
    out = []
    for e in journal.events(kind="challenge_started"):
        p = e.payload
        out.append(
            Challenge(
                name=str(p["name"]),
                account_ref=e.account_ref or "",
                started_at=e.ts,
                ends_at=datetime.fromisoformat(p["ends_at"]),
                starting_equity=Decimal(p["starting_equity"]),
                goal_pct=Decimal(p["goal_pct"]),
                max_drawdown_pct=_dec(p.get("max_drawdown_pct")),
                max_risk_pct=_dec(p.get("max_risk_pct")),
                require_stop=bool(p.get("require_stop", True)),
                playbook=p.get("playbook") or None,
                stopped_at=stopped.get(str(p["name"])),
            )
        )
    return out


def score(journal: Journal, c: Challenge, now: datetime, equity: Decimal | None = None) -> Score:
    """How `c` stands at `now`. `equity`: the account's equity now, open positions included,
    when the caller has the broker; without it, the last snapshot or the closed trades."""
    end = min(c.end, now)
    results = trade_results(journal, account_ref=c.account_ref)
    trades = [t for t in results.trades if c.started_at <= t.opened_at and t.closed_at <= end]
    realized = sum((t.pnl for t in trades), ZERO)
    snaps = [
        (e.ts, Decimal(e.payload["equity"]))
        for e in journal.events(
            kind="equity_snapshot", account_ref=c.account_ref, since=c.started_at
        )
        if e.ts <= end
    ]
    if equity is None or c.over(now):
        equity = snaps[-1][1] if snaps and not trades_after(trades, snaps[-1][0]) else None
        if equity is None:
            equity = c.starting_equity + realized
    curve = _curve(c, trades, snaps) + [equity]
    drawdown = _max_drawdown(curve)
    ret = (equity - c.starting_equity) / c.starting_equity * 100
    breaks = tuple(_breaks(journal, c, end, results.trades))
    state, why = "running", ""
    if breaks:
        state, why = "failed", f"a rule was broken: {breaks[0]}"
    elif c.max_drawdown_pct is not None and drawdown > c.max_drawdown_pct:
        state = "failed"
        why = f"it fell {drawdown:.1f}% from its high, past the {c.max_drawdown_pct:f}% limit"
    elif c.over(now):
        state = "passed" if ret >= c.goal_pct else "missed"
    return Score(c, equity, ret, drawdown, summarize(trades), breaks, state, why)


def trades_after(trades: list[Trade], ts: datetime) -> bool:
    """Whether a trade closed after `ts`, so a snapshot then is out of date."""
    return any(t.closed_at > ts for t in trades)


def _curve(
    c: Challenge, trades: list[Trade], snaps: list[tuple[datetime, Decimal]]
) -> list[Decimal]:
    """Equity through the challenge: the start, after each closed trade (on what's closed),
    and each snapshot (open positions at their price then), in time order."""
    points: list[tuple[datetime, Decimal]] = [(c.started_at, c.starting_equity)]
    running = c.starting_equity
    for t in sorted(trades, key=lambda t: t.closed_at):
        running += t.pnl
        points.append((t.closed_at, running))
    points += snaps
    return [v for _, v in sorted(points, key=lambda p: p[0])]


def _max_drawdown(curve: list[Decimal]) -> Decimal:
    peak, worst = curve[0], ZERO
    for v in curve:
        peak = max(peak, v)
        if peak > 0:
            worst = max(worst, (peak - v) / peak * 100)
    return worst


def _breaks(journal: Journal, c: Challenge, end: datetime, every: tuple[Trade, ...]) -> list[str]:
    """Each buy during the challenge that broke one of its rules, in words."""
    orders = {
        e.order_id or "": e.payload["order"]
        for e in journal.events(kind="order", account_ref=c.account_ref)
    }
    playbooks = {
        e.ticket_id: e.payload.get("playbook")
        for e in journal.events(kind="proposal", account_ref=c.account_ref, since=c.started_at)
    }
    # a buy that closes a written option isn't a new trade
    covering = {(t.symbol, t.closed_at) for t in every if t.short}
    out: list[str] = []
    seen: set[str] = set()
    for fill in journal.events(kind="fill", account_ref=c.account_ref, since=c.started_at):
        order = orders.get(fill.order_id or "")
        if fill.ts > end or order is None or fill.order_id in seen:
            continue
        intent = order["intent"]
        symbol = intent["instrument"]["symbol"]
        if intent["side"] != "buy" or (symbol, fill.ts) in covering:
            continue
        if intent.get("source") == "expiry" or fill.payload.get("price") is None:
            continue
        seen.add(fill.order_id or "")
        option = intent["instrument"].get("option")
        qty = Decimal(str(intent["quantity"]))  # what the order set out to risk
        price = Decimal(fill.payload["price"])
        stop = _dec(intent.get("stop_loss"))
        day = f"{fill.ts:%b} {fill.ts.day}"
        if c.playbook and playbooks.get(fill.ticket_id) != c.playbook:
            used = playbooks.get(fill.ticket_id)
            how = f"with the {used} playbook" if used else "with no playbook"
            out.append(f"{day} {symbol}: bought {how}, not {c.playbook}")
        if option:
            risk: Decimal | None = price * qty * int(option.get("multiplier", 100))
        elif stop is None:
            risk = None
            if c.require_stop:
                out.append(f"{day} {symbol}: bought with no stop-loss")
        else:
            risk = max(price - stop, ZERO) * qty
        if risk is not None and c.max_risk_pct is not None:
            pct = risk / c.starting_equity * 100
            if pct > c.max_risk_pct:
                out.append(
                    f"{day} {symbol}: risked {pct:.1f}% of the account, over "
                    f"{c.max_risk_pct.normalize():f}%"
                )
    return out


def _opt(value: Decimal | None) -> str | None:
    return None if value is None else str(value)


def _dec(value: Any) -> Decimal | None:
    return None if value is None else Decimal(str(value))
