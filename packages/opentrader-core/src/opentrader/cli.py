"""`opentrader` command line: `chat` with the agent, `connect` accounts, and the `connectors`,
`rules`, `playbooks`, `skills`, `halt`, `resume`, `risk` and `journal` commands."""

from __future__ import annotations

import argparse
import getpass
import json
import math
import os
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from . import __version__
from .builtin import BUILTIN_CONNECTORS
from .connectors import (
    AuthField,
    ConnectorError,
    ConnectorRef,
    ConnectorRegistry,
    KeychainUnavailableError,
    MissingCredentialsError,
    credential_sources,
    forget_credentials,
    require_keychain,
    resolve_credentials,
    store_credentials,
)
from .connectors.credentials import env_names
from .connectors.tools import broker_tools, market_data_tools
from .core.models import Side
from .core.ports import BrokerPort, MarketDataPort, Port
from .governance import (
    GATE_APPROVED,
    HARD_LIMITS,
    HARD_MAX_AUTO_NOTIONAL,
    MarketCalendar,
    OrderGate,
    RiskLimits,
    StandingRule,
    StandingRules,
    Ticket,
    trade_tools,
)
from .governance.calendar import MARKET_TZ
from .journal import Journal, JournalEvent
from .models.gateway import AisuiteGateway, AssistantTurn, ToolCall
from .playbooks import Library, Playbook, PlaybookError, load_library, skill_tools, system_prompt
from .runtime.engine import (
    DEFAULT_SYSTEM_PROMPT,
    Engine,
    EventHandler,
    Session,
    TierPolicy,
    ToolRun,
)
from .tools import BUILTIN_TOOLS, ToolRegistry, ToolSpec

DEFAULT_MODEL = "anthropic:claude-sonnet-5-5"
DEFAULT_DATA = "yfinance"
DEFAULT_BROKER = "paper"
EXIT_WORDS = {"exit", "quit", ":q"}


def home() -> Path:
    """Where opentrader keeps its files (env OPENTRADER_HOME, default ~/.opentrader)."""
    return Path(os.environ.get("OPENTRADER_HOME") or "~/.opentrader").expanduser()


def halt_path() -> Path:
    return home() / "HALT"


def build_registry(
    data: MarketDataPort | None = None,
    broker: BrokerPort | None = None,
    gate: OrderGate | None = None,
) -> ToolRegistry:
    registry = ToolRegistry()
    registry.register_all(BUILTIN_TOOLS)
    if data is not None:
        registry.register_all(market_data_tools(data))
    if broker is not None:
        registry.register_all(broker_tools(broker))
    if gate is not None:
        registry.register_all(trade_tools(gate, gate.broker.account().account_ref))
    return registry


def connector_registry() -> ConnectorRegistry:
    connectors = ConnectorRegistry()
    for cls in BUILTIN_CONNECTORS:
        connectors.register(cls())
    connectors.discover()
    for err in connectors.discovery_errors:
        print(f"warning: plugin {err.entry_point} failed to load: {err.error}", file=sys.stderr)
    return connectors


def _open(connectors: ConnectorRegistry, ref: str, explicit: dict[str, str], **context: Any) -> Any:
    parsed = ConnectorRef.parse(ref)
    descriptor = connectors.get(parsed.connector).descriptor
    creds = resolve_credentials(descriptor, parsed.account, explicit)
    return connectors.open(parsed, creds, "paper", account=parsed.account, **context)


def open_connectors(
    data_ref: str | None,
    data_dir: str | None,
    paper_state: str | None,
    broker_ref: str = DEFAULT_BROKER,
) -> tuple[MarketDataPort | None, BrokerPort | None]:
    """Open the market data feed and the broker. Phase 1 trades on paper accounts only.

    With no data feed named, a broker that also serves market data (Alpaca) is used for both;
    otherwise the default feed is Yahoo Finance.
    """
    connectors = connector_registry()
    try:
        broker_desc = connectors.get(ConnectorRef.parse(broker_ref).connector).descriptor
    except Exception as exc:
        print(f"warning: no broker ({exc}); trading is off", file=sys.stderr)
        broker_desc = None
    if data_ref is None:
        serves_data = broker_desc is not None and Port.MARKET_DATA in broker_desc.ports
        data_ref = broker_ref if serves_data else DEFAULT_DATA
    try:
        data = _open(connectors, data_ref, {"directory": data_dir} if data_dir else {})
    except Exception as exc:
        print(f"warning: no market data ({exc}); quotes and trading are off", file=sys.stderr)
        return None, None
    if broker_desc is None:
        return data, None
    if data_ref == broker_ref:
        return data, data  # one adapter serves both ports
    explicit = {"state_path": paper_state} if paper_state else {}
    try:
        broker = _open(connectors, broker_ref, explicit, market_data=data)
    except Exception as exc:
        print(f"warning: could not open {broker_ref} ({exc}); trading is off", file=sys.stderr)
        return data, None
    return data, broker


def _confirm(prompt: str) -> bool:
    try:
        return input(prompt).strip().lower() in {"y", "yes"}
    except (EOFError, KeyboardInterrupt):  # Ctrl-D or Ctrl-C at a prompt means no
        print()
        return False


def ask_approval(spec: ToolSpec, call: ToolCall) -> bool:
    print(f"\n  {spec.name} wants to run with {json.dumps(call.arguments)}")
    return _confirm("  Approve? [y/N] ")


def format_ticket(ticket: Ticket) -> str:
    i = ticket.intent
    qty = f"{i.quantity.normalize():f}"
    how = f"limit {i.limit_price}" if i.limit_price is not None else "market"
    est = ""
    if ticket.est_notional is not None:
        est = f", about ${ticket.est_notional:,.2f} at {ticket.est_price}"
    where = f"{ticket.mode} account {i.account_ref}"
    if ticket.playbook:
        where += f", {ticket.playbook} playbook"
    lines = [
        f"  Order ticket {ticket.ticket_id} ({where})",
        f"    {i.side.value.upper()} {qty} {i.instrument.symbol} {how}{est}",
    ]
    if i.rationale:
        lines.append(f"    Why: {i.rationale}")
    lines.append(f"    Risk checks: all {len(ticket.report.checks)} passed")
    return "\n".join(lines)


def ask_ticket(ticket: Ticket) -> bool:
    print("\n" + format_ticket(ticket))
    return _confirm("  Place this order? [y/N] ")


def show_auto_approval(ticket: Ticket, rule: StandingRule) -> None:
    print("\n" + format_ticket(ticket))
    print(f"  Approved by standing rule {rule.rule_id} ({rule.describe()})")
    print(f"  Revoke it with: opentrader rules revoke {rule.rule_id}")


def render(kind: str, data: Any) -> None:
    if kind == "tool_start":
        print(f"  · {data.name}({json.dumps(data.arguments)})", file=sys.stderr)
    elif kind == "tool_end" and isinstance(data, ToolRun) and not data.ok:
        print(f"  · {data.call.name} failed: {data.result}", file=sys.stderr)
    elif kind == "tool_end" and isinstance(data, ToolRun) and data.call.name == "propose_order":
        res = data.result
        if isinstance(res, dict) and res.get("outcome") != "submitted":
            print(f"  · ticket {res.get('ticket_id')} {res.get('message')}", file=sys.stderr)
    elif kind == "thinking":
        print(data, file=sys.stderr)


def journaling(journal: Journal, model: str, then: EventHandler) -> EventHandler:
    """Record model turns and tool runs in the journal, then pass events on."""

    def handle(kind: str, data: Any) -> None:
        if kind == "model_turn" and isinstance(data, AssistantTurn):
            journal.record(
                "model_turn",
                {
                    "model": model,
                    "text": data.text,
                    "tool_calls": [
                        {"name": c.name, "arguments": c.arguments} for c in data.tool_calls
                    ],
                    "usage": data.usage,
                },
            )
        elif kind == "tool_end" and isinstance(data, ToolRun):
            journal.record(
                "tool_run",
                {
                    "name": data.call.name,
                    "arguments": data.call.arguments,
                    "ok": data.ok,
                    "decided_by": data.decision.decided_by,
                    "error": None if data.ok else str(data.result),
                },
            )
        then(kind, data)

    return handle


def library() -> Library:
    lib = load_library(home())
    for err in lib.errors:
        print(f"warning: {err}", file=sys.stderr)
    return lib


def chat(
    model: str | None,
    data_ref: str | None,
    data_dir: str | None,
    paper_state: str | None,
    risk_config: str | None = None,
    journal_path: str | None = None,
    broker_ref: str = DEFAULT_BROKER,
    playbook_name: str | None = None,
) -> int:
    try:
        limits = RiskLimits.load(Path(risk_config) if risk_config else None)
    except (ValueError, OSError) as exc:
        print(f"error: risk settings in {risk_config}: {exc}", file=sys.stderr)
        return 2
    lib = library()
    playbook: Playbook | None = None
    try:
        if playbook_name:
            playbook = lib.get_playbook(playbook_name)
            limits = limits.tightened(playbook.risk)
        skills = lib.skills_for(playbook)
    except (PlaybookError, ValueError) as exc:
        where = f"playbook {playbook_name}: " if playbook_name else ""
        print(f"error: {where}{exc}", file=sys.stderr)
        return 2
    model = (
        model
        or (playbook.model if playbook else None)
        or os.environ.get("OPENTRADER_MODEL")
        or DEFAULT_MODEL
    )
    journal = Journal(journal_path or ":memory:")
    journal.record(
        "session_start",
        {
            "model": model,
            "data": data_ref,
            "playbook": playbook_name,
            "limits": limits.describe(),
        },
    )
    data, broker = open_connectors(data_ref, data_dir, paper_state, broker_ref)
    gate = None
    standing = StandingRules(journal) if journal_path else None
    if data is not None and broker is not None:
        gate = OrderGate(
            broker,
            data,
            journal,
            limits,
            ask_ticket,
            standing=standing,
            on_auto_approve=show_auto_approval,
            halt_path=halt_path(),
            playbook=playbook_name,
        )
        gate.sync()  # snapshot opening equity and pick up orders that filled while away
    registry = build_registry(data, broker, gate)
    if skills:
        registry.register_all(skill_tools(skills))
    if playbook is not None and playbook.tools is not None:
        wanted = set(playbook.tools) | ({"load_skill", "read_skill_file"} if skills else set())
        missing = sorted(set(playbook.tools) - set(registry.names()))
        if missing:
            print(
                f"warning: playbook {playbook.name} lists tools this session does not have: "
                + ", ".join(missing),
                file=sys.stderr,
            )
        registry = registry.only(wanted)
    engine = Engine(
        AisuiteGateway(),
        registry,
        TierPolicy(approver=ask_approval, gate_approved=GATE_APPROVED),
        on_event=journaling(journal, model, render),
    )
    session = Session(
        model=model, system_prompt=system_prompt(DEFAULT_SYSTEM_PROMPT, playbook, skills)
    )
    feed = (data_ref or "data") if data is not None else "no data"
    account = broker.account().account_ref if broker is not None else "no broker"
    if playbook is not None:
        account += f" · {playbook.name} playbook"
    print(f"opentrader {__version__} · {model} · {feed} · {account} · type 'exit' to quit")
    if halt_path().exists():
        print("trading is halted; run `opentrader resume` to allow orders again")
    rules = standing.active() if standing is not None else []
    if rules and gate is not None:
        noun = "rule approves" if len(rules) == 1 else "rules approve"
        print(
            f"{len(rules)} standing {noun} some paper orders without asking; see `opentrader rules`"
        )
    while True:
        try:
            text = input("\nyou> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if not text:
            continue
        if text.lower() in EXIT_WORDS:
            return 0
        try:
            result = engine.run(session, text)
        except Exception as exc:  # keep the session alive on provider errors
            print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
            continue
        if gate is not None:
            for order in gate.sync():
                print(f"  · order {order.order_id} is now {order.status.value}", file=sys.stderr)
        print(f"\nopentrader> {result.text}")


def _find_connector(connectors: ConnectorRegistry, ref: str) -> tuple[ConnectorRef, Any] | None:
    try:
        parsed = ConnectorRef.parse(ref)
        return parsed, connectors.get(parsed.connector)
    except (ValueError, ConnectorError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return None


def _ask(field: AuthField) -> str:
    if field.help:
        print(f"  {field.label}: {field.help}")
    prompt = f"  {field.label}{'' if field.required else ' (optional, Enter to skip)'}: "
    return (getpass.getpass(prompt) if field.secret else input(prompt)).strip()


def _usage(parsed: ConnectorRef, connector: Any) -> str:
    ports = connector.descriptor.ports
    flag = "--broker" if Port.BROKER in ports else "--data"
    return f"opentrader chat {flag} {parsed}"


def connect(ref: str, check: bool = True) -> int:
    """Ask for a connector's credentials, check them, and save them to the OS keychain."""
    found = _find_connector(connector_registry(), ref)
    if found is None:
        return 2
    parsed, connector = found
    desc = connector.descriptor
    if "paper" not in desc.modes:
        print(f"error: {desc.title} has no paper mode; paper accounts only", file=sys.stderr)
        return 2
    if not any(f.required or f.secret for f in desc.auth_fields):
        print(f"{desc.title} needs no keys; use it with: {_usage(parsed, connector)}")
        return 0
    required = [f for f in desc.auth_fields if f.required]
    names = ", ".join(env_names(desc.id, parsed.account, f)[-1] for f in required)
    try:
        require_keychain()
    except KeychainUnavailableError as exc:
        print(f"error: {exc}; set {names} in your environment instead", file=sys.stderr)
        return 1
    print(f"Connecting {desc.title} as {parsed}.")
    if desc.docs_url:
        print(f"Get your paper account keys from {desc.docs_url}")
    print("Values go to your OS keychain, not a file. The agent never sees them.")
    values: dict[str, str] = {}
    try:
        for field in desc.auth_fields:
            value = _ask(field)
            if not value and field.required:
                print(f"error: {field.label} is required; nothing was saved", file=sys.stderr)
                return 2
            if value:
                values[field.key] = value
    except (EOFError, KeyboardInterrupt):
        print("\ncancelled; nothing was saved")
        return 1
    if check:
        try:
            result = connector.validate(values, "paper")
        except Exception as exc:
            result = None
            error = f"{type(exc).__name__}: {exc}"
        else:
            error = result.error
        if result is None or not result.ok:
            print(f"error: {parsed} refused these: {error}; nothing was saved", file=sys.stderr)
            return 1
        print(f"Checked: {result.identity or 'ok'}")
    try:
        written = store_credentials(desc, parsed.account, values)
    except KeychainUnavailableError as exc:
        print(f"error: {exc}; set {names} in your environment instead", file=sys.stderr)
        return 1
    print(f"Saved {len(written)} values to the OS keychain (service 'opentrader').")
    for _field, source in credential_sources(desc, parsed.account):
        if source not in (None, "keychain"):
            print(f"note: {source} is set in your environment and wins over the keychain")
    print(f"Use it with: {_usage(parsed, connector)}")
    return 0


def disconnect(ref: str) -> int:
    found = _find_connector(connector_registry(), ref)
    if found is None:
        return 2
    parsed, connector = found
    try:
        removed = forget_credentials(connector.descriptor, parsed.account)
    except KeychainUnavailableError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if removed:
        print(f"Removed {len(removed)} saved values for {parsed} from the OS keychain.")
    else:
        print(f"Nothing was saved for {parsed} in the OS keychain.")
    return 0


def _ports(connector: Any) -> str:
    return ", ".join(sorted(p.value for p in connector.descriptor.ports))


def list_connectors() -> int:
    connectors = connector_registry()
    rows = sorted(connectors.descriptors(), key=lambda d: d.id)
    width = max((len(d.id) for d in rows), default=0)
    title_width = max((len(d.title) for d in rows), default=0)
    print(f"  {'id':<{width}}  {'name':<{title_width}}  {'serves':<20}  needs")
    for d in rows:
        keys = ", ".join(f.key for f in d.auth_fields if f.required) or "no keys"
        ports = ", ".join(sorted(p.value for p in d.ports))
        print(f"  {d.id:<{width}}  {d.title:<{title_width}}  {ports:<20}  {keys}")
    for err in connectors.discovery_errors:
        print(f"  {err.entry_point:<{width}}  failed to load: {err.error}")
    print("check one with: opentrader connectors --check <connector>:<account>")
    return 1 if connectors.discovery_errors else 0


def check_connector(connectors: ConnectorRegistry, ref: str) -> bool:
    """Show where each credential comes from (never the value) and make one real call."""
    found = _find_connector(connectors, ref)
    if found is None:
        return False
    parsed, connector = found
    desc = connector.descriptor
    print(f"{parsed} ({desc.title}: {_ports(connector)})")
    for field, source in credential_sources(desc, parsed.account):
        if source == "keychain":
            where = "from the OS keychain"
        elif source:
            where = f"from {source}"
        else:
            where = "not set" + ("" if field.required else " (optional)")
        print(f"  {field.label}: {where}")
    try:
        creds = resolve_credentials(desc, parsed.account)
    except MissingCredentialsError as exc:
        labels = ", ".join(f.label for f in exc.fields)
        names = ", ".join(env_names(desc.id, parsed.account, f)[-1] for f in exc.fields)
        print(f"  check: skipped, missing {labels}")
        print(f"  run `opentrader connect {parsed}` or set {names}")
        return False
    try:
        result = connector.validate(creds, "paper")
    except Exception as exc:
        print(f"  check: failed, {type(exc).__name__}: {exc}")
        return False
    if not result.ok:
        print(f"  check: failed, {result.error}")
        return False
    print(f"  check: ok, {result.identity or 'connected'}")
    return True


def check_connectors(refs: list[str]) -> int:
    connectors = connector_registry()
    results = [check_connector(connectors, ref) for ref in refs]
    return 0 if all(results) else 1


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
        limit = Decimal(str(args.max_notional))
    except InvalidOperation:
        print(f"error: --max-notional {args.max_notional!r} is not a number", file=sys.stderr)
        return 2
    sides = [Side(args.side)] if args.side else [Side.BUY, Side.SELL]
    expires = None
    if args.days is not None:
        try:
            if not math.isfinite(args.days) or args.days <= 0:
                raise ValueError
            expires = datetime.now(UTC) + timedelta(days=args.days)
        except (ValueError, OverflowError):
            print(
                f"error: --days must be a positive number of days, not {args.days}", file=sys.stderr
            )
            return 2
    symbols = [s for group in args.symbol or [] for s in group.split(",")]
    try:
        rule = store.add(
            limit,
            symbols=symbols,
            sides=sides,
            account_ref=args.account,
            playbook=args.playbook,
            max_per_day=args.per_day,
            expires_at=expires,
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


def list_playbooks() -> int:
    lib = library()
    if not lib.playbooks:
        print("no playbooks installed")
        return 0
    width = max(len(n) for n in lib.playbooks)
    for pb in sorted(lib.playbooks.values(), key=lambda p: p.name):
        print(f"  {pb.name:<{width}}  {pb.description}  [{pb.source}]")
        if pb.risk:
            limits = ", ".join(f"{k} = {json.dumps(v)}" for k, v in pb.risk.items())
            print(f"  {'':<{width}}  tighter limits: {limits}")
    print("use one with: opentrader chat --playbook <name>")
    print(f"add your own in {home() / 'playbooks'}/<name>/PLAYBOOK.md")
    return 0


def list_skills() -> int:
    lib = library()
    if not lib.skills:
        print("no skills installed")
        return 0
    width = max(len(n) for n in lib.skills)
    for skill in sorted(lib.skills.values(), key=lambda s: s.name):
        print(f"  {skill.name:<{width}}  {skill.description}  [{skill.source}]")
    print(f"add your own in {home() / 'skills'}/<name>/SKILL.md")
    return 0


def summarize(event: JournalEvent) -> str:
    p = event.payload
    if event.kind == "proposal":
        i = p["intent"]
        how = f"limit {i['limit_price']}" if i.get("limit_price") else i["order_type"]
        why = f" ({i['rationale']})" if i.get("rationale") else ""
        return f"{i['side']} {i['quantity']} {i['instrument']['symbol']} {how}{why}"
    if event.kind == "risk_check":
        failed = [f"{c['name']}: {c['detail']}" for c in p["checks"] if not c["passed"]]
        return "passed" if p["passed"] else "blocked: " + "; ".join(failed)
    if event.kind == "order":
        o = p["order"]
        fill = f" at {o['avg_fill_price']}" if o.get("avg_fill_price") else ""
        return f"{event.order_id} {o['status']}{fill}"
    if event.kind == "approval":
        return f"approved by {p['approval']['approved_by']}"
    if event.kind == "rule_added":
        return f"{p['rule']['rule_id']} {StandingRule.from_payload(p['rule']).describe()}"
    if event.kind == "rule_revoked":
        return f"{p['rule_id']} revoked by {p['by']}"
    if event.kind == "decline":
        return f"declined by {p['by']}" + (f" ({p['reason']})" if p.get("reason") else "")
    if event.kind == "fill":
        return f"{p['quantity']} at {p['price']}"
    if event.kind == "tool_run":
        return f"{p['name']} {'ok' if p['ok'] else 'failed: ' + str(p['error'])}"
    if event.kind == "model_turn":
        calls = ", ".join(c["name"] for c in p["tool_calls"])
        return f"called {calls}" if calls else (p.get("text") or "")[:80]
    return json.dumps(p, default=str)[:100]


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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="opentrader")
    parser.add_argument("--version", action="version", version=f"opentrader {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)
    state = home()
    risk_default = os.environ.get("OPENTRADER_RISK", str(state / "risk.toml"))
    journal_default = os.environ.get("OPENTRADER_JOURNAL", str(state / "journal.db"))

    chat_cmd = sub.add_parser("chat", help="talk to the agent in this terminal")
    chat_cmd.add_argument(
        "--model",
        help="aisuite model string, provider:model (default: the playbook's model, else env "
        f"OPENTRADER_MODEL, else {DEFAULT_MODEL})",
    )
    chat_cmd.add_argument(
        "--playbook",
        default=os.environ.get("OPENTRADER_PLAYBOOK") or None,
        help="a desk persona with its own skills and tighter limits (env OPENTRADER_PLAYBOOK)",
    )
    chat_cmd.add_argument(
        "--data",
        default=os.environ.get("OPENTRADER_DATA") or None,
        help="market data connector: yfinance, csv or alpaca (env OPENTRADER_DATA; default: "
        "the broker's own data if it has any, else yfinance)",
    )
    chat_cmd.add_argument(
        "--broker",
        default=os.environ.get("OPENTRADER_BROKER") or DEFAULT_BROKER,
        help="broker account: paper (the simulator) or alpaca:paper (env OPENTRADER_BROKER)",
    )
    chat_cmd.add_argument("--data-dir", help="folder of <SYMBOL>.csv files, for --data csv")
    chat_cmd.add_argument(
        "--paper-state",
        default=os.environ.get("OPENTRADER_PAPER_STATE", str(state / "paper.json")),
        help="file that keeps the paper account between runs; empty string for in-memory",
    )
    chat_cmd.add_argument(
        "--risk", default=risk_default, help="risk limits TOML (env OPENTRADER_RISK)"
    )
    chat_cmd.add_argument(
        "--journal",
        default=journal_default,
        help="SQLite journal file; empty string for in-memory (env OPENTRADER_JOURNAL)",
    )

    connect_cmd = sub.add_parser("connect", help="save a connector's keys to the OS keychain")
    connect_cmd.add_argument("ref", help="connector and account label, such as alpaca:paper")
    connect_cmd.add_argument(
        "--no-check", action="store_true", help="save without calling the service first"
    )
    disconnect_cmd = sub.add_parser("disconnect", help="remove a connector's saved keys")
    disconnect_cmd.add_argument("ref", help="the same ref given to connect, such as alpaca:paper")
    connectors_cmd = sub.add_parser("connectors", help="list installed connectors or check one")
    connectors_cmd.add_argument(
        "--check",
        action="append",
        metavar="REF",
        help="check a connector account's credentials with one real call; can repeat",
    )

    rules_cmd = sub.add_parser("rules", help="list, add or revoke standing approval rules")
    rules_cmd.add_argument("--journal", default=journal_default)
    rules_cmd.add_argument("--all", action="store_true", help="include revoked and expired rules")
    rules_sub = rules_cmd.add_subparsers(dest="rules_command")
    add_cmd = rules_sub.add_parser("add", help="approve some paper orders without asking")
    add_cmd.add_argument(
        "--max-notional",
        required=True,
        help=f"largest order it approves, in dollars (at most {HARD_MAX_AUTO_NOTIONAL})",
    )
    add_cmd.add_argument(
        "--symbol", action="append", help="only these symbols; repeat or use commas"
    )
    add_cmd.add_argument("--side", choices=["buy", "sell"], help="only buys or only sells")
    add_cmd.add_argument("--account", help="only this account, such as alpaca:paper")
    add_cmd.add_argument("--playbook", help="only sessions running this playbook")
    add_cmd.add_argument("--per-day", type=int, help="at most this many approvals a day")
    add_cmd.add_argument("--days", type=float, help="expire after this many days")
    add_cmd.add_argument("--note", help="a reminder of why you added it")
    revoke_cmd = rules_sub.add_parser("revoke", help="remove a standing rule")
    revoke_cmd.add_argument("rule_id")

    sub.add_parser("playbooks", help="list installed playbooks (desk personas)")
    sub.add_parser("skills", help="list installed skills")

    sub.add_parser("halt", help="block every new order (kill switch)")
    sub.add_parser("resume", help="lift the kill switch")
    risk_cmd = sub.add_parser("risk", help="show the risk limits in force")
    risk_cmd.add_argument("--risk", default=risk_default)
    risk_cmd.add_argument("--playbook", help="show the limits as this playbook tightens them")
    journal_cmd = sub.add_parser("journal", help="show recent proposals, checks and orders")
    journal_cmd.add_argument("--journal", default=journal_default)
    journal_cmd.add_argument("-n", "--limit", type=int, default=30)
    journal_cmd.add_argument("--ticket", help="show every event for one ticket")
    journal_cmd.add_argument("--all", action="store_true", help="include model turns and tool runs")

    args = parser.parse_args(argv)
    if args.command == "chat":
        paper = str(Path(args.paper_state).expanduser()) if args.paper_state else None
        journal = str(Path(args.journal).expanduser()) if args.journal else None
        risk = str(Path(args.risk).expanduser()) if args.risk else None
        return chat(
            args.model, args.data, args.data_dir, paper, risk, journal, args.broker, args.playbook
        )
    if args.command == "connect":
        return connect(args.ref, check=not args.no_check)
    if args.command == "disconnect":
        return disconnect(args.ref)
    if args.command == "connectors":
        return check_connectors(args.check) if args.check else list_connectors()
    if args.command == "rules":
        path = str(Path(args.journal).expanduser()) if args.journal else ""
        if args.rules_command == "add":
            return add_rule(path, args)
        if args.rules_command == "revoke":
            return revoke_rule(path, args.rule_id)
        return list_rules(path, args.all)
    if args.command == "playbooks":
        return list_playbooks()
    if args.command == "skills":
        return list_skills()
    if args.command == "halt":
        return halt()
    if args.command == "resume":
        return resume()
    if args.command == "risk":
        return show_risk(str(Path(args.risk).expanduser()) if args.risk else None, args.playbook)
    if args.command == "journal":
        path = str(Path(args.journal).expanduser()) if args.journal else ""
        return show_journal(path, args.limit, args.ticket, args.all)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
