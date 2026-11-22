"""`halt`, `resume`, `usage`, `risk`, `live` and `rules`: the limits around trading."""

from __future__ import annotations

import argparse
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from ..core.paths import strategy, strategy_names
from ..governance import (
    HARD_LIMITS,
    HARD_MAX_AUTO_NOTIONAL,
    MAX_CRYPTO_STOP_LIMIT_PCT,
    LiveAccounts,
    MarketCalendar,
    RiskLimits,
    StandingRules,
    is_live_ref,
    paper_only,
)
from ..governance.calendar import MARKET_TZ
from ..governance.live import PAPER_ONLY_ENV
from ..governance.usage import (
    UsageLimits,
    UsageMeter,
    hosted,
    month_name,
    usage_path,
)
from ..journal import Journal
from ..playbooks import PlaybookError
from .common import _open, connector_registry, halt_path, library


def _money(value: Decimal) -> str:
    return f"${value:,.2f}"


def halt() -> int:
    path = halt_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()
    print(f"trading halted: every new order is blocked until `opentrader resume` ({path})")
    return 0


def resume() -> int:
    path = halt_path()
    if path.exists():
        path.unlink()
        print("trading resumed")
    else:
        print("trading was not halted")
    return 0


def show_usage(journal_path: str | None) -> int:
    """`opentrader usage`: this month's model calls by model and surface, and the caps."""
    if not journal_path:
        print(
            "error: usage is kept in the journal; set --journal or OPENTRADER_JOURNAL to a file",
            file=sys.stderr,
        )
        return 2
    path = usage_path()
    meter = UsageMeter(Journal(journal_path), path)
    try:
        limits: UsageLimits | None = meter.limits()
    except ValueError as exc:
        limits = None
        print(f"error: usage caps in {path}: {exc}; every model call is refused", file=sys.stderr)
    month = meter.month()
    total = month.total
    print(f"model usage in {month_name(month.start)} (New York time)")
    print(f"  {_tokens(total)}")
    if limits is not None and limits.monthly_tokens:
        print(f"  cap {_cap_left(total.tokens, limits.monthly_tokens)}")
    elif limits is not None:
        print("  no monthly cap")
    if month.by_model:
        print("by model")
    for model, tally in sorted(month.by_model.items()):
        line = f"  {model}: {_tokens(tally)}"
        if limits is not None:
            cost = limits.cost(model, tally)
            if cost is not None:
                line += f", about ${cost:,.2f}"
            own = limits.models.get(model)
            if own is not None and own.monthly_tokens:
                line += f"; cap {_cap_left(tally.tokens, own.monthly_tokens)}"
        print(line)
    if month.by_surface:
        print("by surface")
    for surface, tally in sorted(month.by_surface.items()):
        print(f"  {surface}: {_tokens(tally)}")
    where = str(path) if path.exists() else f"{path} (no file: no caps)"
    print(f"caps from {where}" + (", set by your provider" if hosted() else ""))
    return 0 if limits is not None else 1


def _tokens(tally: Any) -> str:
    calls = f"{tally.calls:,} call{'s' * (tally.calls != 1)}"
    text = (
        f"{tally.tokens:,} tokens ({tally.input_tokens:,} in, {tally.output_tokens:,} out), {calls}"
    )
    if tally.unknown:
        text += f", {tally.unknown:,} with no token count from the provider"
    return text


def _cap_left(used: int, cap: int) -> str:
    if used >= cap:
        return f"{cap:,} tokens: reached, model calls are refused until next month"
    return f"{cap:,} tokens: {cap - used:,} left ({used * 100 // cap}% used)"


def show_risk(risk_config: str | None, playbook_name: str | None = None) -> int:
    path = Path(risk_config) if risk_config else None
    try:
        limits = RiskLimits.load(path)
    except (ValueError, OSError) as exc:
        print(f"error: risk settings in {risk_config}: {exc}", file=sys.stderr)
        return 2
    source = str(path) if path and path.exists() else "defaults (no risk file found)"
    if playbook_name:
        try:
            limits = limits.tightened(library().get_playbook(playbook_name).risk)
        except (PlaybookError, ValueError) as exc:
            print(f"error: playbook {playbook_name}: {exc}", file=sys.stderr)
            return 2
        source += f", tightened by the {playbook_name} playbook"
    print(f"risk limits from {source}")
    for name, value in limits.describe().items():
        print(f"  {name} = {value}")
    print(f"  halted = {'yes' if halt_path().exists() else 'no'}")
    print("hard limits (no setting or rule can go past these)")
    for name, cap in HARD_LIMITS.items():
        print(f"  {name} <= {cap}")
    print(f"  0 < crypto_stop_limit_pct <= {MAX_CRYPTO_STOP_LIMIT_PCT} (higher is stricter)")
    print(f"  standing rules approve paper orders only, up to ${HARD_MAX_AUTO_NOTIONAL:,} each")
    calendar = MarketCalendar(limits.market_closed_dates)
    today = datetime.now(UTC).astimezone(MARKET_TZ).date()
    upcoming = []
    for offset in range(0, 120):
        day = today + timedelta(days=offset)
        why = calendar.closure(day)
        if why and day.weekday() < 5:
            upcoming.append(f"{day.isoformat()}  {why}")
        if len(upcoming) == 3:
            break
    if upcoming:
        print("next market holidays")
        for line in upcoming:
            print(f"  {line}")
    return 0


def live_accounts(journal_path: str, args: argparse.Namespace) -> int:
    """`opentrader live`: list, turn on or turn off real money for one strategy on one
    account (the current strategy unless --strategy names another)."""
    if not journal_path:
        print(
            "error: live trading is turned on in the journal, which is off; set --journal or "
            "OPENTRADER_JOURNAL",
            file=sys.stderr,
        )
        return 2
    name = getattr(args, "live_strategy", None) or strategy()
    if args.live_command in ("enable", "disable") and name not in strategy_names():
        print(f"error: there is no strategy {name!r}", file=sys.stderr)
        return 2
    accounts = LiveAccounts(Journal(journal_path, strategy=name))
    if args.live_command == "disable":
        if getattr(args, "all", False):
            names = accounts.disable_everywhere(args.ref)
            if names:
                print(f"Real money is off on {args.ref} for {', '.join(names)}.")
            else:
                print(f"Real money was not on for any strategy on {args.ref}.")
            return 0
        if accounts.disable(args.ref, strategy=name):
            print(f"Real money is off for {name} on {args.ref}; its orders are blocked again.")
        else:
            print(f"Real money was not on for {name} on {args.ref}.")
        return 0
    if args.live_command == "enable":
        return _enable_live(accounts, args, name)
    found = accounts.all()
    if not found:
        print("Real money is off for every strategy; orders on live accounts are blocked.")
        print("Turn it on for this strategy with: opentrader live enable alpaca:live")
        return 0
    for a in found:
        print(f"  {a.describe()}, since {a.enabled_at:%Y-%m-%d %H:%M} UTC")
    print("Turn one off with: opentrader live disable <ref> --strategy <name>")
    return 0


def _enable_live(accounts: LiveAccounts, args: argparse.Namespace, name: str) -> int:
    ref = args.ref
    if paper_only():
        print(
            f"error: this opentrader is paper-only ({PAPER_ONLY_ENV} is set, as the hosted "
            "gateway sets it): live trading can't be turned on here",
            file=sys.stderr,
        )
        return 2
    if not is_live_ref(ref):
        print(
            f"error: {ref} is not a live account; live refs end in :live, such as alpaca:live",
            file=sys.stderr,
        )
        return 2
    try:
        max_order = Decimal(str(args.max_order))
        per_day = int(args.max_orders_per_day)
        if not max_order.is_finite():  # nan or inf, which compare as an error, not a number
            raise ValueError(args.max_order)
    except (InvalidOperation, ValueError):
        print("error: --max-order and --max-orders-per-day must be numbers", file=sys.stderr)
        return 2
    try:
        broker = _open(connector_registry(), ref, {})
        account = broker.account()
    except Exception as exc:
        print(f"error: could not open {ref}: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    if getattr(broker, "mode", "paper") != "live":
        print(f"error: {ref} opened a paper account; nothing to turn on", file=sys.stderr)
        return 2
    number = account.account_number
    print(f"{ref} is a REAL-MONEY account: {number or 'no account number given'}")
    print(f"  equity ${account.equity:,.2f}, cash ${account.cash:,.2f}")
    print(f"Turning real money on lets the {name} strategy's agent propose orders here.")
    print("Your other strategies stay as they are. Each order:")
    print(f"  - is at most ${max_order:,.2f} and one of at most {per_day} a day,")
    print("    on top of every limit in risk.toml;")
    print("  - asks you first: type live in the terminal, or tick Real money in the web UI;")
    print("  - is never approved by a standing rule, an unattended run or a Telegram tap.")
    expected = number or "live"
    try:
        typed = input(f"Type {expected} to turn it on: ").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        typed = ""
    if typed != expected:
        print("Not turned on.")
        return 1
    try:
        found = accounts.enable(ref, number, max_order, per_day, strategy=name)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"Live trading is on: {found.describe()}.")
    print(f"Turn it off with: opentrader live disable {ref} --strategy {name}")
    return 0


def _rules_store(journal_path: str) -> StandingRules | None:
    if not journal_path:
        print(
            "error: standing rules live in the journal, which is off; set --journal or "
            "OPENTRADER_JOURNAL",
            file=sys.stderr,
        )
        return None
    return StandingRules(Journal(journal_path))


def list_rules(journal_path: str, everything: bool = False) -> int:
    store = _rules_store(journal_path)
    if store is None:
        return 2
    records = [r for r in store.records() if everything or r.status == "active"]
    if not records:
        print("no standing rules; every order asks you first")
        print("add one with: opentrader rules add --max-notional 500")
        return 0
    for r in records:
        status = "" if r.status == "active" else f"  [{r.status}]"
        note = f"  ({r.rule.note})" if r.rule.note else ""
        print(f"  {r.rule.rule_id}  {r.rule.describe()}{note}{status}")
    print("revoke one with: opentrader rules revoke <id>")
    return 0


def add_rule(journal_path: str, args: argparse.Namespace) -> int:
    store = _rules_store(journal_path)
    if store is None:
        return 2
    try:
        rule = store.add_from_text(
            args.max_notional,
            days=args.days,
            side=args.side,
            symbols=args.symbol or [],
            account_ref=args.account,
            playbook=args.playbook,
            max_per_day=args.per_day,
            note=args.note or "",
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"added standing rule {rule.rule_id}: {rule.describe()}")
    print("orders it covers are placed without asking, once every risk check passes")
    print(f"revoke it with: opentrader rules revoke {rule.rule_id}")
    return 0


def revoke_rule(journal_path: str, rule_id: str) -> int:
    store = _rules_store(journal_path)
    if store is None:
        return 2
    try:
        rule = store.revoke(rule_id)
    except KeyError as exc:
        print(f"error: {exc.args[0]}", file=sys.stderr)
        return 1
    print(f"revoked {rule.rule_id}: {rule.describe()}; those orders ask you again")
    return 0
