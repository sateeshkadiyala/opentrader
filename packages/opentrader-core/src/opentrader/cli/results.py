"""`journal`, `report`, `challenge`, `backtest`, `options` and `strategies`: what happened,
and what would have."""

from __future__ import annotations

import argparse
import json
import sys
import textwrap
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from ..backtest import (
    STRATEGIES,
    BacktestError,
    BacktestStore,
    Costs,
    StrategyError,
    journal_signals,
    load_signals_csv,
    parse_params,
    result_json,
    run_backtest,
)
from ..connectors import (
    ConnectorRef,
)
from ..core.options import EXPIRY_EVENTS, OptionsDataPort
from ..core.paths import home
from ..core.ports import MarketDataPort, Port
from ..governance import (
    Review,
    RiskLimits,
    StandingRule,
    is_live_ref,
)
from ..governance.calendar import MARKET_TZ
from ..journal import Journal, JournalEvent, trade_results
from ..journal.challenges import (
    Challenge,
    Score,
    challenges,
    parse_name,
    score,
    start_challenge,
    stop_challenge,
)
from ..journal.results import Summary, review_summary
from ..playbooks import PlaybookError
from .common import (
    DEFAULT_DATA,
    SetupError,
    _need_journal,
    _open,
    _path,
    connector_registry,
    library,
    open_connectors,
)

# a specialist's answer; "desk_consult" is what journals wrote before teams were renamed
CONSULT_EVENTS = ("team_consult", "desk_consult")


def _team(p: dict[str, Any]) -> str | None:
    """The team on an event; older journals call it "desk"."""
    return p.get("team") or p.get("desk")


def consult_words(p: dict[str, Any]) -> str:
    """A `team_consult` event in words: who was asked what, and what they said."""
    who = f"the {p.get('role', '?')} on {p.get('model', '?')} ({_team(p) or '?'} team)"
    question = textwrap.shorten(str(p.get("question") or ""), 160, placeholder="…")
    tools = p.get("tools") or []
    how = []
    if tools:
        how.append(f"used {', '.join(tools)}")
    if p.get("seconds") is not None:
        how.append(f"{float(p['seconds']):.1f}s")
    if p.get("tokens"):
        how.append(f"{int(p['tokens']):,} tokens")
    after = f" ({'; '.join(how)})" if how else ""
    if p.get("error"):
        return f"asked {who}: {question!r}; no answer: {p['error']}{after}"[:400]
    plain = str(p.get("answer") or "").replace("**", "").replace("`", "")
    answer = textwrap.shorten(plain, 200, placeholder="…")
    return f"asked {who}: {question!r}; answered: {answer}{after}"[:500]


def _from(intent: dict[str, Any]) -> str:
    """Where the user's own order came from, so it's easy to spot in the journal: the web UI's
    order ticket (or its option ticket, stop and target forms), or its Close button."""
    if intent.get("source") != "user":
        return ""
    if str(intent.get("rationale") or "").startswith("closed from the web UI"):
        return " from Close in the web UI"
    return " from the order ticket"


def _market_time(stamp: object) -> str:
    """An ISO time as New York time, the zone the market and the rest of the UI use."""
    try:
        when = datetime.fromisoformat(str(stamp))
    except ValueError:
        return f"{stamp}"
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return when.astimezone(MARKET_TZ).strftime("%b %d %H:%M New York time")


def summarize(event: JournalEvent) -> str:
    p = event.payload
    if event.kind == "proposal":
        i = p["intent"]
        how = f"limit {i['limit_price']}" if i.get("limit_price") else i["order_type"]
        why = f" ({i['rationale']})" if i.get("rationale") else ""
        team = f" by the {_team(p)} team" if _team(p) else ""
        return f"{i['side']} {i['quantity']} {i['instrument']['symbol']} {how}{_from(i)}{team}{why}"
    if event.kind == "risk_check":
        failed = [f"{c['name']}: {c['detail']}" for c in p["checks"] if not c["passed"]]
        return "passed" if p["passed"] else "blocked: " + "; ".join(failed)
    if event.kind == "order":
        o = p["order"]
        fill = f" at {o['avg_fill_price']}" if o.get("avg_fill_price") else ""
        return f"{event.order_id} {o['status']}{fill}"
    if event.kind == "approval":
        by = p["approval"]["approved_by"]
        return f"approved by {by}" + (" (your click in the web UI)" if by == "web:local" else "")
    if event.kind == "rule_added":
        return f"{p['rule']['rule_id']} {StandingRule.from_payload(p['rule']).describe()}"
    if event.kind == "rule_revoked":
        return f"{p['rule_id']} revoked by {p['by']}"
    if event.kind == "decline":
        return f"declined by {p['by']}" + (f" ({p['reason']})" if p.get("reason") else "")
    if event.kind == "ticket_reviewed":
        return review_words(p)
    if event.kind == "ui_login":
        return f"ui sign-in by {p.get('user')} from {p.get('ip')}"
    if event.kind == "ui_login_failed":
        what = {"sign_in": "sign-in"}.get(p.get("at", ""), f"code at a {p.get('at')}")
        locked = "; that address is locked out for 15 minutes" if p.get("locked") else ""
        return f"ui {what} failed from {p.get('ip')}{locked}"
    if event.kind == "ui_logout":
        n = p.get("sessions", 0)
        return f"ui signed out everywhere from {p.get('ip')} ({n} session{'s' * (n != 1)})"
    if event.kind in CONSULT_EVENTS:
        return consult_words(p)
    if event.kind == "fill":
        return f"{p['quantity']} at {p['price']}"
    if event.kind == "settlement_stops":
        return str(p.get("message") or "")
    if event.kind in EXPIRY_EVENTS:  # "AAPL 190 call exercised: bought 100 AAPL at 190"
        return str(p.get("message") or f"{p.get('symbol', '?')} {p.get('settled', 'settled')}")
    if event.kind == "tool_run":
        return f"{p['name']} {'ok' if p['ok'] else 'failed: ' + str(p['error'])}"
    if event.kind == "signal":
        sig = p["signal"]
        side = sig.get("side") or "idea"
        return f"{side} {sig['instrument']['symbol']} from {sig.get('source', '?')}"
    if event.kind == "signal_handled":
        tickets = ", ".join(p.get("tickets") or [])
        return f"{p['signal_id']}: " + (f"tickets {tickets}" if tickets else str(p["outcome"])[:80])
    if event.kind == "risk_changed":
        changes = "; ".join(
            f"{c.get('name', '?')} {c.get('old') or 'none'} to {c.get('new') or 'none'}"
            for c in p.get("changes") or []
        )
        return f"risk limits changed by {p.get('by', '?')}: {changes}"[:300]
    if event.kind == "signal_retry":
        return f"{p.get('signal_id', '?')} retried by {p.get('by', '?')}"
    if event.kind == "signal_failed":
        return f"{p.get('signal_id', '?')} failed: {str(p.get('error') or '')[:120]}"
    if event.kind == "order_error":
        return f"the broker refused it: {str(p.get('error') or '')[:120]}"
    if event.kind == "protective_stop":
        stop = f"stop-loss {p.get('stop_price')} (stop-limit, limit {p.get('limit_price')})"
        state = p.get("state")
        if state == "placed":
            return f"{stop} placed as {p.get('stop_order_id', '?')}"
        if state == "failed":
            return f"{stop} NOT placed: {str(p.get('error') or '')[:120]}"
        if state == "dropped":
            return f"{stop} not needed: {p.get('reason', 'nothing filled')}"
        if state == "placing":
            return f"{stop} being placed"
        return f"{stop} placed once the buy fills"
    if event.kind == "job_run":
        tickets = ", ".join(p.get("tickets") or [])
        if p.get("error"):
            return f"{p.get('job', '?')} failed: {str(p['error'])[:120]}"
        return f"{p.get('job', '?')} ran" + (f": tickets {tickets}" if tickets else ", no order")
    if event.kind == "session_start":
        book = f", {p['playbook']} playbook" if p.get("playbook") else ""
        book += f", {_team(p)} team" if _team(p) else ""
        return f"{p.get('source', '?')} session on {p.get('model', '?')}{book}"
    if event.kind == "equity_snapshot":
        return f"equity {p.get('equity')}"
    if event.kind == "inbox_released":
        return "back in the inbox (not placed)"
    if event.kind in ("notice_sent", "notice_refused", "notice_closed"):
        if event.kind == "notice_sent":
            return f"sent to {p.get('ref', '?')}"
        if event.kind == "notice_closed":
            return f"message updated: {p.get('status', '?')}"
        return f"refused a tap from {p.get('sender', '?')} on {p.get('ref', '?')}"
    if event.kind in ("notify_sent", "notify_failed"):
        what = NOTIFY_WORDS.get(str(p.get("kind")), str(p.get("kind", "a message")))
        many = f" ({p['combined']} in one message)" if p.get("combined") else ""
        if event.kind == "notify_sent":
            return f"{what} sent to {p.get('ref', '?')}{many}"
        tries = f" (try {p['tries']})" if p.get("tries") else ""
        error = str(p.get("error") or "")[:120]
        return f"{what} to {p.get('ref', '?')} failed{tries}: {error}"
    if event.kind in ("brief_sent", "brief_failed"):
        if event.kind == "brief_sent":
            return f"morning brief sent to {p.get('ref', '?')}"
        return f"morning brief to {p.get('ref', '?')} failed: {str(p.get('error') or '')[:120]}"
    if event.kind == "live_enabled":
        return (
            f"live trading on by {p.get('by', '?')}, up to ${p.get('max_order_notional')} an "
            f"order, {p.get('max_orders_per_day')} orders a day"
        )
    if event.kind == "live_disabled":
        return f"live trading off by {p.get('by', '?')}"
    if event.kind == "tv_alert_added":
        return f"TradingView alert {p.get('name', '?')} for {', '.join(p.get('symbols') or [])}"
    if event.kind == "mcp_tier_changed":
        return (
            f"MCP {p.get('server', '?')} {p.get('tool', '?')}: {p.get('old', '?')} to "
            f"{p.get('new', '?')} by {p.get('by', '?')}"
        )
    if event.kind == "tv_alert_revoked":
        return f"TradingView alert {p.get('name', '?')} revoked"
    if event.kind == "queued":
        return f"waiting in the inbox (from {p.get('origin', '?')})"
    if event.kind == "inbox_added":
        return f"in the inbox until {_market_time(p.get('expires_at'))}"
    if event.kind == "inbox_resolved":
        return f"{p['status']} by {p['by']}" + (f": {p['note']}" if p.get("note") else "")
    if event.kind in ("inbox_claimed", "halted", "resumed"):
        return f"by {p.get('by', '?')}"
    if event.kind == "model_turn":
        calls = ", ".join(c["name"] for c in p["tool_calls"])
        return f"called {calls}" if calls else (p.get("text") or "")[:80]
    return json.dumps(p, default=str)[:100]


NOTIFY_WORDS = {
    "tickets": "ticket alert",
    "fills": "fill alert",
    "exits": "stop or target alert",
    "expiries": "expiry alert",
    "failures": "failure alert",
    "halts": "halt alert",
    "loss_limit": "loss limit alert",
    "test": "test message",
}


def review_words(p: dict[str, Any]) -> str:
    """A `ticket_reviewed` event in words: the verdict, why, and what it did to the order."""
    review = Review.from_payload(p)
    if review is None:
        return json.dumps(p, default=str)[:100]
    text = review.describe()
    took = " (its verdict from the review you saw)" if p.get("reused") else ""
    if not took and review.seconds:
        took = f" ({review.seconds:.1f}s)"
    return (text + took)[:400]


def show_journal(journal_path: str, limit: int, ticket: str | None, everything: bool) -> int:
    if not journal_path:
        print("the journal is off (in-memory only); set --journal or OPENTRADER_JOURNAL")
        return 0
    if not Path(journal_path).is_file():
        print(f"no journal yet at {journal_path}")
        return 0
    journal = Journal(journal_path)
    events = journal.events(ticket_id=ticket, limit=limit, newest_first=True)
    if not (everything or ticket):
        noise = {"model_turn", "tool_run", "session_start", "equity_snapshot"}
        events = [e for e in events if e.kind not in noise]
    for e in reversed(events):
        local = e.ts.astimezone().strftime("%Y-%m-%d %H:%M:%S")
        print(f"{local}  {e.kind:<12} {e.ticket_id or '':<12}  {summarize(e)}")
    return 0


def _signed(value: Decimal) -> str:
    return f"{'+' if value >= 0 else '-'}${abs(value):,.2f}"


def _summary_line(s: Summary) -> str:
    rate = f" ({s.win_rate:.0f}% won)" if s.win_rate is not None else ""
    noun = "trade" if s.trades == 1 else "trades"
    return f"{s.trades} closed {noun}, {s.wins} won, {s.losses} lost{rate}"


def show_report(
    journal_path: str,
    days: float | None,
    account: str | None,
    playbook: str | None,
    limit: int = 20,
) -> int:
    if not journal_path:
        print("the journal is off (in-memory only); set --journal or OPENTRADER_JOURNAL")
        return 0
    if not Path(journal_path).is_file():
        print(f"no journal yet at {journal_path}")
        return 0
    since = datetime.now(UTC) - timedelta(days=days) if days else None
    journal = Journal(journal_path)
    results = trade_results(journal, since=since, account_ref=account, playbook=playbook)
    window = f"the last {days:g} days" if days else "all time"
    scope = ", ".join(x for x in (account, f"{playbook} playbook" if playbook else None) if x)
    print(f"results for {window}" + (f" ({scope})" if scope else ""))
    s = results.summary
    print(f"  {_summary_line(s)}")
    if s.trades:
        parts = [f"P&L {_signed(s.pnl)}"]
        if s.average_win is not None:
            parts.append(f"average win {_signed(s.average_win)}")
        if s.average_loss is not None:
            parts.append(f"average loss {_signed(s.average_loss)}")
        if s.profit_factor is not None:
            parts.append(f"profit factor {s.profit_factor:.2f}")
        print("  " + " · ".join(parts))
        if s.average_r is not None:
            noun = "trade" if s.with_stop == 1 else "trades"
            print(f"  average {s.average_r:+.2f}R over {s.with_stop} {noun} with a stop-loss")
    line = review_summary(journal, results, since=since, account_ref=account).describe()
    if line:
        print(f"  {line}")
    groups = results.by_playbook()
    if len(groups) > 1 or (groups and None not in groups):
        print("by playbook")
        for name, g in sorted(groups.items(), key=lambda kv: kv[0] or ""):
            rate = f"{g.win_rate:.0f}% won" if g.win_rate is not None else ""
            noun = "trade " if g.trades == 1 else "trades"
            print(f"  {name or '(none)':<12} {g.trades:>4} {noun}  {rate:>8}  {_signed(g.pnl)}")
    teams = results.by_team()
    if any(name is not None for name in teams):
        print("by team")
        for name, g in sorted(teams.items(), key=lambda kv: kv[0] or ""):
            rate = f"{g.win_rate:.0f}% won" if g.win_rate is not None else ""
            noun = "trade " if g.trades == 1 else "trades"
            print(f"  {name or '(none)':<12} {g.trades:>4} {noun}  {rate:>8}  {_signed(g.pnl)}")
    if results.trades:
        print("recent trades")
        for t in results.trades[-limit:]:
            qty = f"{t.quantity.normalize():f}"
            r = f"  {t.r_multiple:+.2f}R" if t.r_multiple is not None else ""
            closed = t.closed_at.astimezone(MARKET_TZ).date()  # the market's day, not the machine's
            print(
                f"  {closed}  {t.symbol:<6} {qty} @ {t.entry_price}"
                f" -> {t.exit_price}  {_signed(t.pnl)}{r}  {t.exit}"
                + (f"  {t.playbook}" if t.playbook else "")
            )
    if results.open_lots:
        print("still open")
        for lot in results.open_lots:
            qty = f"{lot.quantity.normalize():f}"
            opened = lot.opened_at.astimezone(MARKET_TZ).date()
            print(f"  {lot.symbol:<6} {qty} @ {lot.price} since {opened}")
    if results.unmatched_sells:
        print(
            f"  ({results.unmatched_sells} sells had no buy in the journal to match, such as "
            "shares bought before opentrader; they are left out)"
        )
    return 0


# -- paper challenges ------------------------------------------------------------------------


def challenge_command(args: argparse.Namespace, journal_path: str | None) -> int:
    journal = _need_journal(journal_path)
    if journal is None:
        return 2
    now = datetime.now(UTC)
    what = args.challenge_command or "status"
    try:
        if what == "start":
            return start_challenge_cmd(args, journal, now)
        if what == "stop":
            c = stop_challenge(journal, args.name, now)
            print(f"stopped {c.name}")
            _print_score(score(journal, c, now))
            return 0
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    every = challenges(journal)
    if args.name and what == "status":
        try:
            args.name = parse_name(args.name)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
    if what == "list":
        if not every:
            print("no challenges yet; start one with `opentrader challenge start NAME`")
        for c in reversed(every):
            s = score(journal, c, now)
            print(
                f"  {c.name:<20} {c.account_ref:<14} {_challenge_state(s):<22} {s.return_pct:+.2f}%"
            )
        return 0
    wanted = [c for c in every if (c.name == args.name if args.name else not c.over(now))]
    if not wanted:
        print(
            f"no challenge called {args.name}"
            if args.name
            else "no challenge running; `opentrader challenge list` shows past ones"
        )
        return 0 if not args.name else 2
    equity = _challenge_equity(args, wanted)
    for c in wanted:
        _print_score(score(journal, c, now, equity.get(c.account_ref)))
    return 0


def start_challenge_cmd(args: argparse.Namespace, journal: Journal, now: datetime) -> int:
    if is_live_ref(args.broker):
        print("error: challenges are for paper accounts only", file=sys.stderr)
        return 2
    _, broker = open_connectors(args.data, args.data_dir, _path(args.paper_state), args.broker)
    if broker is None:
        print(f"error: can't open {args.broker}", file=sys.stderr)
        return 2
    account = broker.account()
    if is_live_ref(account.account_ref):
        print("error: challenges are for paper accounts only", file=sys.stderr)
        return 2
    if args.playbook:
        try:
            library().get_playbook(args.playbook)
        except PlaybookError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
    c = start_challenge(
        journal,
        name=args.name,
        account_ref=account.account_ref,
        starting_equity=account.equity,
        days=args.days,
        goal_pct=args.goal,
        max_drawdown_pct=args.max_drawdown or None,
        max_risk_pct=args.max_risk or None,
        require_stop=not args.no_stop,
        playbook=args.playbook,
        now=now,
    )
    print(f"started {c.name} on {c.account_ref} from ${c.starting_equity:,.2f}")
    for rule in c.rules(MARKET_TZ):
        print(f"  {rule}")
    print("trades opened from now on count; `opentrader challenge` shows how it stands")
    return 0


def _challenge_equity(args: argparse.Namespace, wanted: list[Challenge]) -> dict[str, Decimal]:
    """The broker's equity now, for a running challenge on its account (open positions at
    today's prices); empty when it can't be read."""
    try:
        _, broker = open_connectors(args.data, args.data_dir, _path(args.paper_state), args.broker)
        account = broker.account() if broker is not None else None
    except Exception:
        return {}
    if account is None or account.account_ref not in {c.account_ref for c in wanted}:
        return {}
    return {account.account_ref: account.equity}


def _challenge_state(s: Score) -> str:
    left = s.challenge.end - datetime.now(UTC)
    if s.state == "running":
        days = max(left.days, 0)
        return f"running, {days} day{'s' * (days != 1)} left"
    words = {"passed": "passed", "failed": "failed", "missed": "missed the goal"}
    return {**words, "stopped": "stopped early"}[s.state]


def _print_score(s: Score) -> None:
    c = s.challenge
    print(f"{c.name} on {c.account_ref}: {_challenge_state(s)}")
    print(
        f"  equity ${s.equity:,.2f} ({s.return_pct:+.2f}% of +{c.goal_pct.normalize():f}%), "
        f"max drawdown {s.max_drawdown_pct:.2f}%"
    )
    if s.trades.trades:
        print(f"  {_summary_line(s.trades)}, P&L {_signed(s.trades.pnl)}")
    if s.why:
        print(f"  failed: {s.why}")
    elif s.state == "running" and s.goal_reached:
        print("  goal reached: keep to the rules until it ends to pass")
    for b in s.breaks[1:]:
        print(f"  also: {b}")
    print("  rules: " + "; ".join(c.rules(MARKET_TZ)))


# -- backtests ------------------------------------------------------------------------------


def backtest_limits(risk_config: str | None, playbook_name: str | None) -> RiskLimits:
    """The limits a live ticket would get: risk.toml, tightened by the playbook."""
    try:
        limits = RiskLimits.load(Path(risk_config) if risk_config else None)
    except (ValueError, OSError) as exc:
        raise SetupError(f"risk settings in {risk_config}: {exc}") from None
    if playbook_name:
        try:
            limits = limits.tightened(library().get_playbook(playbook_name).risk)
        except (PlaybookError, ValueError) as exc:
            raise SetupError(f"playbook {playbook_name}: {exc}") from None
    return limits


def open_data(data_ref: str | None, data_dir: str | None, broker_ref: str) -> MarketDataPort:
    """Just the market data feed, chosen as for a chat: the named feed, else the broker's own
    data if it serves any, else Yahoo Finance."""
    connectors = connector_registry()
    if data_ref is None:
        try:
            desc = connectors.get(ConnectorRef.parse(broker_ref).connector).descriptor
            data_ref = broker_ref if Port.MARKET_DATA in desc.ports else DEFAULT_DATA
        except Exception:
            data_ref = DEFAULT_DATA
    try:
        return _open(connectors, data_ref, {"directory": data_dir} if data_dir else {})
    except Exception as exc:
        raise SetupError(f"no market data from {data_ref}: {exc}") from None


def _percent(text: str) -> Decimal:
    """A percentage on the command line: 5 or 2.5, from 0 to 100."""
    try:
        value = Decimal(text.strip().rstrip("%"))
    except ArithmeticError:
        raise argparse.ArgumentTypeError(f"not a percentage: {text}") from None
    if not (value.is_finite() and 0 <= value <= 100):
        raise argparse.ArgumentTypeError("a percentage is 0 to 100")
    return value


def _day(text: str) -> date:
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a date like 2024-01-31") from None


def _backtest_money(text: str) -> Decimal:
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise argparse.ArgumentTypeError(f"{text!r} is not a number") from None
    if not value.is_finite() or value < 0:
        raise argparse.ArgumentTypeError("must be zero or more")
    return value


def _pct(value: Any) -> str:
    return "n/a" if value is None else f"{value:+.2f}%"


def print_backtest(out: dict[str, Any], limit: int) -> None:
    s = out["summary"]
    print(
        f"{out['strategy']} on {', '.join(out['symbols'])}, {out['start']} to {out['end']}"
        f" ({out['settings']})"
    )
    print(
        f"  ${out['starting_equity']:,.2f} -> ${out['final_equity']:,.2f}  "
        f"return {_pct(out['return_pct'])}  a year {_pct(out['cagr_pct'])}  "
        f"max drawdown {_pct(out['max_drawdown_pct'])}"
    )
    extra = [f"buy and hold {_pct(out['buy_and_hold_pct'])}"]
    if out["sharpe"] is not None:
        extra.append(f"Sharpe {out['sharpe']:.2f}")
    extra.append(f"in the market {out['exposure_pct']:.0f}% of days")
    print("  " + " · ".join(extra))
    rate = f" ({s['win_rate_pct']:.0f}% won)" if s["win_rate_pct"] is not None else ""
    noun = "trade" if s["trades"] == 1 else "trades"
    print(f"  {s['trades']} {noun}, {s['wins']} won, {s['losses']} lost{rate}")
    if s["trades"]:
        parts = []
        if s["profit_factor"] is not None:
            parts.append(f"profit factor {s['profit_factor']:.2f}")
        if s["average_r"] is not None:
            parts.append(f"average {s['average_r']:+.2f}R")
        if out["average_days_held"] is not None:
            parts.append(f"held {out['average_days_held']:.0f} days on average")
        exits = ", ".join(f"{n} {k}" for k, n in sorted(out["exits"].items()))
        parts.append(f"exits: {exits}")
        print("  " + " · ".join(parts))
    if out["sized_by"]:
        sized = ", ".join(f"{k} {n}" for k, n in sorted(out["sized_by"].items()))
        print(f"  sizes set by: {sized}")
    if out["skipped_entries"]:
        skipped = ", ".join(f"{n} {k}" for k, n in sorted(out["skipped_entries"].items()))
        print(f"  entries skipped: {skipped}")
    for note in out["notes"]:
        print(f"  note: {note}")
    if limit and out["trades"]:
        print("trades")
        for t in out["trades"][-limit:]:
            r = f"  {t['r']:+.2f}R" if t["r"] is not None else ""
            print(
                f"  {t['opened']} -> {t['closed']}  {t['symbol']:<6} {t['quantity']} @ "
                f"{t['entry']} -> {t['exit']}  {_signed(Decimal(str(t['pnl'])))}{r}  "
                f"{t['exit_by']}"
            )
    print("history only: fills are simulated at the next open with slippage, not a forecast")


def run_backtest_cmd(args: argparse.Namespace) -> int:
    today = datetime.now(UTC).date()
    start = args.start or today - timedelta(days=3 * 365)
    end = min(args.end or today, today)
    try:
        params = parse_params(args.set or [])
        limits = backtest_limits(_path(args.risk), args.playbook)
        signals = None
        if args.strategy == "signals":
            if args.signals_file:
                signals = load_signals_csv(Path(args.signals_file).expanduser())
            else:
                journal = _need_journal(_path(args.journal))
                if journal is None:
                    return 1
                signals = journal_signals(journal, args.source, args.author)
        data = open_data(args.data, args.data_dir, args.broker)
        result = run_backtest(
            data,
            args.strategy,
            args.symbols,
            start=start,
            end=end,
            limits=limits,
            equity=args.equity,
            params=params,
            costs=Costs(args.slippage_bps, args.fee),
            playbook=args.playbook,
            signals=signals,
        )
    except (SetupError, BacktestError, StrategyError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print_backtest(result_json(result, trades=max(args.limit, 0)), args.limit)
    if args.save:
        run_id = BacktestStore(home() / "backtests").save(result)
        print(f"saved as {run_id} (open the Backtest page in `opentrader ui` to see it)")
    return 0


def show_options(args: argparse.Namespace) -> int:
    """An option chain around the stock's price, as the agent's get_option_chain sees it."""
    from ..connectors.tools import option_tools

    try:
        data = open_data(args.data, args.data_dir, args.broker)
    except SetupError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if not isinstance(data, OptionsDataPort):
        print(f"error: the {args.data or 'chosen'} data feed has no option chains", file=sys.stderr)
        return 1
    symbol = args.symbol.strip().upper()
    get_expirations, get_chain = option_tools(data)
    try:
        expirations = get_expirations(symbol)
        if not expirations:
            print(f"no listed options for {symbol}")
            return 0
        expiry = args.expiry.isoformat() if args.expiry else expirations[0]
        if expiry not in expirations:
            print(f"error: no {symbol} options expire on {expiry}", file=sys.stderr)
            print("expirations: " + ", ".join(expirations[:12]), file=sys.stderr)
            return 1
        chain = get_chain(symbol, expiry, args.right, args.strikes)
    except Exception as exc:
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    spot = chain.get("underlying_price") or "?"
    print(f"{symbol} at {spot}, options expiring {expiry} (prices per share; x100 a contract)")
    later = [e for e in expirations if e != expiry][:6]
    if later:
        print("  other expirations: " + ", ".join(later))
    for kind in ("calls", "puts"):
        rows = chain.get(kind)
        if rows is None:
            continue
        print(kind)
        head = ("strike", "bid", "ask", "last")
        print(
            f"  {'contract':<22}"
            + "".join(f"{h:>9}" for h in head)
            + f"{'vol':>8}{'OI':>9}{'IV':>8}"
        )
        for r in rows:
            iv = f"{float(r['implied_volatility']):.0%}" if r.get("implied_volatility") else ""
            print(
                f"  {r['contract']:<22}{r['strike']:>9}{r['bid'] or '-':>9}{r['ask'] or '-':>9}"
                f"{r['last'] or '-':>9}{r.get('volume', ''):>8}{r.get('open_interest', ''):>9}"
                f"{iv:>8}"
            )
    return 0


def list_strategies() -> int:
    for name, cls in STRATEGIES.items():
        print(f"{name:<10} {cls.summary}")
        for key, (default, help_text) in cls.params.items():
            print(f"    {key}={default:g}  {help_text}")
    print("signals    Replay the buy and sell calls the journal received (or --signals-file).")
    print("    entry_days=3  days a call's entry price may take to fill")
    print("    max_days=0  sell after this many days (0: no limit)")
    return 0
