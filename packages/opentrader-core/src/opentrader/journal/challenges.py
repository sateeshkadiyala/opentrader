"""Paper challenges: a goal on a paper account, scored from the journal.

A challenge sets a goal ("+5% in 30 days") and the rules to reach it by: the most the account
may fall from its high (max drawdown), the most one trade may risk (as a share of the
starting equity), whether every buy needs a stop-loss, and optionally the one playbook to
trade with. It is recorded as a `challenge_started` event with the account's equity at the
start, and `challenge_ended` when it is stopped early, and `challenge_failed` when it failed on the
broker's equity (open positions at today's prices), which the journal alone can't show again.

Scoring reads only the journal, so it needs no broker: trades opened during the challenge
(first in, first out over the fills from its start, as `trade_results` matches them), the
trades opened during it for the rules, and equity from the start, the daily snapshots and the
P&L realized since the last one, plus the account's equity now when the caller has it.
Positions held before the challenge don't count.

The outcome: a rule broken or the drawdown limit passed fails it at once and for good, as a
funded-trader challenge would; otherwise it passes when the window ends with the goal
reached, and misses when it ends without. One stopped early is "stopped", never passed.
Challenges are for paper accounts only: callers refuse a live one.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, tzinfo
from decimal import Decimal
from typing import Any

from ..core.options import SETTLEMENT_SOURCES
from ..core.serialize import intent_from_json
from ..core.spreads import analyze, describe_intent
from ..governance.calendar import MARKET_TZ
from .results import ZERO, Summary, Trade, fill_time, summarize, trade_results
from .sqlite import Journal, JournalEvent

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

    def rules(self, tz: tzinfo = MARKET_TZ) -> list[str]:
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
    state: str = "running"  # running, passed, failed, missed, stopped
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

    def free() -> bool:
        for c in challenges(journal):
            if c.name == name:
                raise ValueError(f"there's already a challenge called {name}")
            if c.account_ref == account_ref and not c.over(now):
                raise ValueError(f"{account_ref} already has a challenge running: {c.name}")
        return True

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
    # checked and recorded in one transaction: two starts at once can't both pass
    journal.record_when("challenge_started", payload, account_ref=account_ref, allow=free)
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
    when the caller has the broker; without it (and once it's over), the last snapshot plus
    what was realized since. A fail seen with the broker's equity is recorded, and stays."""
    end = min(c.end, now)
    results = trade_results(journal, account_ref=c.account_ref, book_since=c.started_at)
    trades = [t for t in results.trades if t.closed_at <= end]
    snaps = [
        (e.ts, Decimal(e.payload["equity"]))
        for e in journal.events(
            kind="equity_snapshot", account_ref=c.account_ref, since=c.started_at
        )
        if e.ts <= end
    ]
    failed = _failed(journal, c, end)
    if failed is not None and "equity" in failed.payload:
        snaps.append((failed.ts, Decimal(failed.payload["equity"])))  # the equity it failed at
    curve = _curve(c, trades, snaps)
    marked = equity is not None and not c.over(now)
    if equity is not None and marked:
        curve.append(equity)
    else:
        equity = curve[-1]
    drawdown = _max_drawdown(curve)
    ret = (equity - c.starting_equity) / c.starting_equity * 100
    breaks = tuple(_breaks(journal, c, end))
    state, why = "running", ""
    if failed is not None:
        drawdown = max(drawdown, Decimal(str(failed.payload.get("drawdown", 0))))
        state, why = "failed", str(failed.payload.get("why", ""))
    elif breaks:
        state, why = "failed", f"a rule was broken: {breaks[0]}"
    elif c.max_drawdown_pct is not None and drawdown > c.max_drawdown_pct:
        state = "failed"
        why = f"it fell {drawdown:.1f}% from its high, past the {c.max_drawdown_pct:f}% limit"
    elif c.stopped_at is not None and c.stopped_at < c.ends_at and c.over(now):
        state = "stopped"
    elif c.over(now):
        state = "passed" if ret >= c.goal_pct else "missed"
    if state == "failed" and marked and failed is None:
        # the broker's equity isn't in the journal: keep the fail, so it can't pass later
        journal.record_when(
            "challenge_failed",
            {"name": c.name, "why": why, "drawdown": str(drawdown), "equity": str(equity)},
            account_ref=c.account_ref,
            allow=lambda: _failed(journal, c, c.end) is None,
        )
    return Score(c, equity, ret, drawdown, summarize(trades), breaks, state, why)


def _failed(journal: Journal, c: Challenge, end: datetime) -> JournalEvent | None:
    """The recorded fail of `c` by `end`, if any."""
    for e in journal.events(kind="challenge_failed", account_ref=c.account_ref):
        if e.payload.get("name") == c.name and c.started_at <= e.ts <= end:
            return e
    return None


def _curve(
    c: Challenge, trades: list[Trade], snaps: list[tuple[datetime, Decimal]]
) -> list[Decimal]:
    """Equity through the challenge, in time order: the start, each snapshot (open positions
    at their price then), and after each closed trade the last snapshot (or the start) plus
    what was realized since. The last point is the equity at the end."""
    steps = [(t.closed_at, 0, t.pnl) for t in trades] + [(ts, 1, v) for ts, v in snaps]
    points = [c.starting_equity]
    for _, is_snap, value in sorted(steps, key=lambda s: (s[0], s[1])):
        points.append(value if is_snap else points[-1] + value)
    return points


def _max_drawdown(curve: list[Decimal]) -> Decimal:
    peak, worst = curve[0], ZERO
    for v in curve:
        peak = max(peak, v)
        if peak > 0:
            worst = max(worst, (peak - v) / peak * 100)
    return worst


def _breaks(journal: Journal, c: Challenge, end: datetime) -> list[str]:
    """Each trade opened during the challenge that broke one of its rules, in words: a buy,
    or a sale that writes an option."""
    orders = {
        e.order_id or "": e.payload["order"]
        for e in journal.events(kind="order", account_ref=c.account_ref)
    }
    playbooks = {
        e.ticket_id: e.payload.get("playbook")
        for e in journal.events(kind="proposal", account_ref=c.account_ref)
    }
    # a crypto buy's stop-loss, placed by the gate once the buy filled: where it sells at
    # worst is its stop-limit's limit
    crypto_stops = {
        e.order_id or "": _dec(e.payload.get("limit_price"))
        for e in journal.events(kind="protective_stop", account_ref=c.account_ref)
        if e.payload.get("state") == "placed"
    }
    held: dict[str, Decimal] = defaultdict(Decimal)  # net, from every fill on the account
    calls: dict[str, set[str]] = defaultdict(set)  # call contracts, by underlying
    closed: dict[str, Decimal] = defaultdict(Decimal)  # per order: what closed a position
    out: list[str] = []
    seen: set[str] = set()
    fills = journal.events(kind="fill", account_ref=c.account_ref)
    for fill in sorted(fills, key=fill_time):  # as they happened (see `results._leg_fills`)
        order = orders.get(fill.order_id or "")
        if fill_time(fill) > end:
            break
        if order is None or fill.payload.get("price") is None:
            continue
        filled = Decimal(fill.payload["quantity"])
        if filled <= 0:
            continue
        intent = order["intent"]
        oid = fill.order_id or ""
        if intent.get("legs"):  # a spread: its legs are held, its max loss is what it risks
            opened_any = False
            for leg in fill.payload.get("legs") or []:
                sym, n = leg["symbol"], Decimal(str(leg["quantity"]))
                before = held[sym]
                held[sym] += n if leg["side"] == "buy" else -n
                opened_any |= abs(held[sym]) > abs(before)
            if fill_time(fill) < c.started_at or not opened_any or oid in seen:
                continue
            seen.add(oid)
            when = fill_time(fill).astimezone(MARKET_TZ)
            day = f"{when:%b} {when.day}"
            spread = intent_from_json(intent)
            name = describe_intent(spread)
            if c.playbook and playbooks.get(fill.ticket_id) != c.playbook:
                used = playbooks.get(fill.ticket_id)
                how = f"with the {used} playbook" if used else "with no playbook"
                out.append(f"{day} {name}: opened {how}, not {c.playbook}")
            try:
                at_fill = replace(spread, limit_price=Decimal(fill.payload["price"]))
                spread_risk = analyze(at_fill).max_loss * filled / spread.quantity
            except ValueError:
                continue
            if c.max_risk_pct is not None:
                pct = spread_risk / c.starting_equity * 100
                if pct > c.max_risk_pct:
                    out.append(
                        f"{day} {name}: risked {pct:.1f}% of the account, over "
                        f"{c.max_risk_pct.normalize():f}%"
                    )
            continue
        instrument = intent["instrument"]
        symbol = instrument["symbol"]
        option = instrument.get("option")
        buying = intent["side"] == "buy"
        if option and option.get("right") == "call":
            calls[option["underlying"]].add(symbol)
        before = held[symbol]
        held[symbol] += filled if buying else -filled
        # what it opened: a buy past a short, a sale past a long (a written option)
        if buying:
            opened = max(held[symbol], ZERO) - max(before, ZERO)
        else:
            opened = max(-held[symbol], ZERO) - max(-before, ZERO)
        oid = fill.order_id or ""
        closed[oid] += filled - opened
        if fill_time(fill) < c.started_at or opened <= 0 or oid in seen:
            continue
        if intent.get("source") in SETTLEMENT_SOURCES or not (buying or option):
            continue  # a stock sale past what's held isn't scored
        seen.add(oid)
        qty = Decimal(str(intent["quantity"])) - closed[oid]  # what the order set out to risk
        price = Decimal(fill.payload["price"])
        when = fill_time(fill).astimezone(MARKET_TZ)
        day = f"{when:%b} {when.day}"
        did = "bought" if buying else "sold"
        if c.playbook and playbooks.get(fill.ticket_id) != c.playbook:
            used = playbooks.get(fill.ticket_id)
            how = f"with the {used} playbook" if used else "with no playbook"
            out.append(f"{day} {symbol}: {did} {how}, not {c.playbook}")
        stop = _dec(intent.get("stop_loss"))
        if instrument.get("asset_class") == "crypto":
            stop = crypto_stops.get(oid)
        risk: Decimal | None = None
        if option:
            mult = int(option.get("multiplier", 100))
            if buying:
                risk = price * qty * mult  # the premium can all be lost
            elif option.get("right") == "put":
                risk = max(Decimal(str(option["strike"])) - price, ZERO) * qty * mult
            else:
                underlying = option["underlying"]
                short = sum((max(-held[s], ZERO) for s in calls[underlying]), ZERO)
                if held[underlying] < short * mult:
                    out.append(f"{day} {symbol}: sold a call not covered by shares")
        elif stop is not None:
            risk = max(price - stop, ZERO) * qty
        elif c.require_stop and instrument.get("asset_class") != "crypto":
            out.append(f"{day} {symbol}: bought with no stop-loss")
        else:
            # no stop: the whole cost is at risk. Crypto without one isn't a break of the
            # stop rule (it took no stops before), but its full cost counts against max risk.
            risk = price * qty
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
