"""`opentrader` command line: `chat` with the agent, `connect` accounts, and the `connectors`,
`rules`, `playbooks`, `skills`, `desks`, `doctor`, `halt`, `resume`, `risk`, `report` and `journal`
commands, plus `signal`, `alerts`, `chats`, `parse`, `run`, `jobs`, `inbox`, `brief` and
`notify` for work done while nobody is watching."""

from __future__ import annotations

import argparse
import errno
import getpass
import json
import math
import os
import sys
import textwrap
import threading
import time as clock
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta, tzinfo
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal

from . import __version__
from .backtest import (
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
from .backtest.tools import backtest_tools
from .builtin import BUILTIN_CONNECTORS
from .connectors import (
    AuthField,
    ConnectorError,
    ConnectorRef,
    ConnectorRegistry,
    KeychainUnavailableError,
    MissingCredentialsError,
    UnknownConnectorError,
    credential_sources,
    forget_credentials,
    oauth,
    require_keychain,
    resolve_credentials,
    store_credentials,
)
from .connectors.credentials import env_names, store_name
from .connectors.mcp import (
    KEYRING_SERVICE,
    LOGIN_TIMEOUT,
    KeychainOAuthStore,
    McpBridge,
    McpConfigError,
    find_secret,
    load_mcp_config,
    secret_keychain_user,
    shared_bridge,
)
from .connectors.tools import broker_tools, market_data_tools
from .core.models import Instrument, OrderIntent, OrderStatus, Side
from .core.options import EXPIRY_EVENTS, OptionsDataPort, describe_contract, resolve_instrument
from .core.paths import MODES_APPLY, home
from .core.ports import BrokerPort, MarketDataPort, Notifier, Port
from .core.spreads import describe_intent, describe_legs, limit_words, risk_words
from .desks import Consult, Consults, DeskConfig, DeskError, DeskLibrary, lead_prompt, load_desks
from .firstrun import apply_settings, setup
from .governance import (
    GATE_APPROVED,
    HARD_LIMITS,
    HARD_MAX_AUTO_NOTIONAL,
    MAX_CRYPTO_STOP_LIMIT_PCT,
    LiveAccounts,
    MarketCalendar,
    OrderGate,
    ProposalResult,
    Review,
    Reviewer,
    RiskLimits,
    StandingRule,
    StandingRules,
    Ticket,
    is_live_ref,
    paper_only,
    stops_waiting,
    sync_note,
    trade_tools,
)
from .governance.calendar import MARKET_TZ
from .governance.live import DEFAULT_MAX_ORDER as DEFAULT_LIVE_MAX_ORDER
from .governance.live import DEFAULT_MAX_ORDERS_PER_DAY as DEFAULT_LIVE_ORDERS_PER_DAY
from .governance.live import HARD_MAX_ORDER as HARD_LIVE_MAX_ORDER
from .governance.live import PAPER_ONLY_ENV
from .governance.usage import (
    MeteredGateway,
    UsageLimits,
    UsageMeter,
    hosted,
    month_name,
    surface_for,
    usage_path,
)
from .journal import Journal, JournalEvent, results_tools, trade_results
from .journal.challenges import (
    Challenge,
    Score,
    challenges,
    parse_name,
    score,
    start_challenge,
    stop_challenge,
)
from .journal.results import Summary, review_summary
from .models.gateway import AisuiteGateway, AssistantTurn, ToolCall
from .playbooks import Library, Playbook, PlaybookError, load_library, skill_tools, system_prompt
from .playbooks.packs import (
    PackError,
    conflicts,
    export_pack,
    fetch_pack,
    install_pack,
    installed_packs,
    printable,
    read_pack,
    remove_pack,
)
from .runtime.engine import (
    DEFAULT_SYSTEM_PROMPT,
    DEFAULT_TOKEN_BUDGET,
    Engine,
    EventHandler,
    Session,
    TierPolicy,
    ToolRun,
)
from .surfaces.chat import explain_error, missing_key
from .tools import BUILTIN_TOOLS, Tier, ToolRegistry, ToolSpec, tool
from .triggers import (
    Agent,
    Alerts,
    Approvals,
    Automation,
    AutomationConfig,
    Inbox,
    InboxItem,
    SignalQueue,
    WebhookServer,
    manual_signal,
    message_template,
    morning_brief,
    parse_call,
    refused_kind,
)
from .triggers.alerts import Outbox, describe_alerts, destination_id, safe_error, send_safely
from .triggers.config import ALERT_KINDS, LATE_START, Notify
from .triggers.notify import PlaceTicket, drifted
from .triggers.signals import signal_instrument
from .triggers.tradingview import WEBHOOK_PATH

DEFAULT_MODEL = "anthropic:claude-sonnet-5-5"
DEFAULT_DATA = "yfinance"
DEFAULT_BROKER = "paper"
REVIEWER_HELP = (
    "ask this model (provider:model) about each order ticket before you approve it, for this "
    "session, in place of [reviewer] model in risk.toml; the mode stays risk.toml's"
)
DESK_HELP = (
    "a team: the agent you talk to leads it and can ask its specialists, such as a researcher "
    "and a risk manager (see `opentrader desks`)"
)
EXIT_WORDS = {"exit", "quit", ":q"}
SETUP_INSTEAD = "run `opentrader setup` to pick another model"


def halt_path() -> Path:
    return home() / "HALT"


def mcp_path() -> Path:
    """The MCP bridge's server list (env OPENTRADER_MCP, default ~/.opentrader/mcp.toml)."""
    return Path(os.environ.get("OPENTRADER_MCP") or home() / "mcp.toml").expanduser()


def mcp_tools() -> list[Callable[..., Any]]:
    """Tools from the servers in mcp.toml. A broken file or a server that will not start is a
    warning, not a reason to refuse the chat: trading works without them."""
    path = mcp_path()
    if not path.exists():
        return []
    try:
        bridge = shared_bridge(path, home() / "logs")
    except McpConfigError as exc:
        print(f"warning: MCP bridge off: {exc}", file=sys.stderr)
        return []
    if not bridge.warned:
        bridge.warned = True
        for name, error in bridge.errors().items():
            print(f"warning: MCP server {name} is off: {error}", file=sys.stderr)
    return list(bridge.tools())


def build_registry(
    data: MarketDataPort | None = None,
    broker: BrokerPort | None = None,
    gate: OrderGate | None = None,
    source: str = "agent",
) -> ToolRegistry:
    registry = ToolRegistry()
    registry.register_all(BUILTIN_TOOLS)
    if data is not None:
        registry.register_all(market_data_tools(data))
    if broker is not None:
        registry.register_all(broker_tools(broker))
    if gate is not None:
        registry.register_all(trade_tools(gate, gate.broker.account().account_ref, source))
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
    return connectors.open(parsed, creds, ref_mode(parsed), account=parsed.account, **context)


def ref_mode(ref: ConnectorRef) -> Literal["paper", "live"]:
    """A ref whose account is `live` (or `live-...`) opens the real-money account."""
    return "live" if is_live_ref(str(ref)) else "paper"


def open_connectors(
    data_ref: str | None,
    data_dir: str | None,
    paper_state: str | None,
    broker_ref: str = DEFAULT_BROKER,
    problems: list[str] | None = None,
) -> tuple[MarketDataPort | None, BrokerPort | None]:
    """Open the market data feed and the broker. A `:live` broker ref opens a real-money
    account, whose orders stay blocked until `opentrader live enable` turns it on.

    With no data feed named, a broker that also serves market data (Alpaca) is used for both;
    otherwise the default feed is Yahoo Finance. What couldn't be opened, and how to fix it,
    goes to `problems` when given (the web UI shows it), else to stderr.
    """

    def warn(text: str) -> None:
        if problems is None:
            print(f"warning: {text}", file=sys.stderr)
        else:
            problems.append(text)

    connectors = connector_registry()
    try:
        broker_desc = connectors.get(ConnectorRef.parse(broker_ref).connector).descriptor
    except Exception as exc:
        warn(f"no broker ({connector_problem(broker_ref, exc)}); trading is off")
        broker_desc = None
    if data_ref is None:
        serves_data = broker_desc is not None and Port.MARKET_DATA in broker_desc.ports
        data_ref = broker_ref if serves_data else DEFAULT_DATA
    try:
        data = _open(connectors, data_ref, {"directory": data_dir} if data_dir else {})
    except Exception as exc:
        warn(f"no market data ({connector_problem(data_ref, exc)}); quotes and trading are off")
        return None, None
    if broker_desc is None:
        return data, None
    if data_ref == broker_ref:
        return data, data  # one adapter serves both ports
    explicit = {"state_path": paper_state} if paper_state else {}
    try:
        broker = _open(connectors, broker_ref, explicit, market_data=data)
    except Exception as exc:
        warn(f"could not open {broker_ref} ({connector_problem(broker_ref, exc)}); trading is off")
        return data, None
    return data, broker


def connector_problem(ref: str, exc: BaseException) -> str:
    """Why `ref` couldn't be opened, and what fixes it."""
    if isinstance(exc, UnknownConnectorError):
        return f"{exc.args[0] if exc.args else exc}; name an installed one, such as paper:main"
    if isinstance(exc, MissingCredentialsError):
        return f"{exc}; or run `opentrader connect {ref}`"
    if isinstance(exc, ValueError) and "invalid connector ref" in str(exc):
        return f"{exc}; for example alpaca:paper or paper:main"
    return f"{type(exc).__name__}: {exc}; check it with `opentrader connectors --check {ref}`"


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
    if i.stop_price is not None:
        how = f"stop {i.stop_price}"
    elif i.limit_price is not None:
        how = limit_words(i)
    else:
        how = "market"
    est = ""
    if ticket.est_notional is not None:
        est = f", about ${ticket.est_notional:,.2f} at {ticket.est_price}"
    where = f"{ticket.mode} account {i.account_ref}"
    if ticket.playbook:
        where += f", {ticket.playbook} playbook"
    lines = [
        f"  Order ticket {ticket.ticket_id} ({where})",
        f"    {i.side.value.upper()} {qty} {describe_intent(i)} {how}{est}",
    ]
    if i.legs:
        lines.append(f"    Legs: {describe_legs(i)}")
        if risk_words(i):
            lines.append(f"    At expiry: {risk_words(i)}")
    if i.bracketed:
        legs = []
        if i.stop_loss is not None:
            leg = f"stop-loss {i.stop_loss}"
            if ticket.est_price is not None:
                leg += f" (loses about ${(ticket.est_price - i.stop_loss) * i.quantity:,.2f})"
            legs.append(leg)
        if i.take_profit is not None:
            legs.append(f"take-profit {i.take_profit}")
        lines.append(f"    Protected by: {', '.join(legs)}; good until canceled")
    if i.rationale:
        lines.append(f"    Why: {i.rationale}")
    lines.append(f"    Risk checks: all {len(ticket.report.checks)} passed")
    if ticket.review is not None:
        lines.append(f"    {ticket.review.describe()}")
    return "\n".join(lines)


def ask_ticket(ticket: Ticket) -> bool:
    print("\n" + format_ticket(ticket))
    if ticket.mode == "live":
        print(f"  LIVE ORDER: real money in {ticket.intent.account_ref}.")
        try:
            return input("  Type live to place it, anything else to decline: ").strip() == "live"
        except (EOFError, KeyboardInterrupt):
            print()
            return False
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
    elif kind == "tool_end" and isinstance(data, ToolRun) and data.call.name in GATE_APPROVED:
        res = data.result
        if isinstance(res, dict) and res.get("outcome") != "submitted":
            print(f"  · ticket {res.get('ticket_id')} {res.get('message')}", file=sys.stderr)
    elif kind == "consult" and isinstance(data, Consult):
        if data.error:
            print(f"  · the {data.role} couldn't answer: {data.error}", file=sys.stderr)
        else:
            n = len(data.tools)
            used = f"{n} tool{'s' * (n != 1)}, " if n else ""
            print(f"  · the {data.role} answered ({used}{data.seconds:.1f}s)", file=sys.stderr)
    elif kind == "consult_step" and isinstance(data, tuple) and data[1] == "tool_start":
        role, _, call = data
        print(f"    · {role}: {call.name}({json.dumps(call.arguments)})", file=sys.stderr)
    elif kind == "thinking":
        print(data, file=sys.stderr)
    elif kind == "trimmed":
        print(f"  · dropped the {data} oldest messages to keep the chat short", file=sys.stderr)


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
        elif kind == "consult" and isinstance(data, Consult):
            journal.record("desk_consult", data.to_payload())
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


def desk_library() -> DeskLibrary:
    lib = load_desks(home())
    for err in lib.errors:
        print(f"warning: {err}", file=sys.stderr)
    return lib


class SetupError(Exception):
    """A setting that stops a session from starting, such as a bad risk file."""


@dataclass
class Desk:
    """Everything one agent session works with."""

    engine: Engine
    session: Session
    gate: OrderGate | None
    model: str
    playbook: Playbook | None
    data: MarketDataPort | None
    broker: BrokerPort | None
    standing: StandingRules | None
    team: DeskConfig | None = None  # `--desk`: the specialists the lead can consult


def build_desk(
    *,
    model: str | None,
    playbook_name: str | None,
    data_ref: str | None,
    data_dir: str | None,
    paper_state: str | None,
    risk_config: str | None,
    journal: Journal,
    keeps_journal: bool,
    broker_ref: str,
    token_budget: int,
    queue: Callable[[Ticket], None] | None = None,
    source: str = "agent",
    on_event: EventHandler = render,
    ask: Callable[[Ticket], bool] = ask_ticket,
    approver: Callable[[ToolSpec, ToolCall], bool] = ask_approval,
    on_auto_approve: Callable[[Ticket, StandingRule], None] = show_auto_approval,
    reviewer_model: str | None = None,
    desk_name: str | None = None,
) -> Desk:
    """A chat session, or with `queue` an unattended one whose tickets go to the inbox.
    `reviewer_model` (`--reviewer`) asks that model about each ticket in place of the one in
    risk.toml's [reviewer]; the mode still comes from risk.toml. `desk_name` (`--desk`) gives
    the lead an ask_<role> tool per specialist; the desk's playbook and model apply unless
    the session names its own."""
    try:
        limits = RiskLimits.load(Path(risk_config) if risk_config else None)
    except (ValueError, OSError) as exc:
        raise SetupError(f"risk settings in {risk_config}: {exc}") from None
    team: DeskConfig | None = None
    if desk_name:
        try:
            team = desk_library().get(desk_name)
        except DeskError as exc:
            raise SetupError(str(exc)) from None
        playbook_name = playbook_name or team.playbook
    lib = library()
    playbook: Playbook | None = None
    try:
        if playbook_name:
            playbook = lib.get_playbook(playbook_name)
            limits = limits.tightened(playbook.risk)
        skills = lib.skills_for(playbook)
    except (PlaybookError, ValueError) as exc:
        where = f"playbook {playbook_name}: " if playbook_name else ""
        raise SetupError(f"{where}{exc}") from None
    model = (
        model
        or (team.model if team else None)
        or (playbook.model if playbook else None)
        or os.environ.get("OPENTRADER_MODEL")
        or DEFAULT_MODEL
    )
    if reviewer_model:
        try:  # checked like risk.toml's, so a typo fails here and not on the first order
            replace(limits, reviewer_model=reviewer_model.strip())
        except ValueError as exc:
            raise SetupError(f"--reviewer: {exc}") from None
    described = limits.describe()
    if reviewer_model:
        described["reviewer_model"] = f"{reviewer_model} (--reviewer)"
    journal.record(
        "session_start",
        {
            "model": model,
            "data": data_ref,
            "playbook": playbook_name,
            "limits": described,
            "source": source,
            **({"desk": desk_name} if team else {}),
        },
    )
    data, broker = open_connectors(data_ref, data_dir, paper_state, broker_ref)
    meter = UsageMeter.of(journal, usage_path())  # every model call, against usage.toml
    gate = None
    # Unattended runs never use standing rules: every ticket waits for the user.
    standing = StandingRules(journal) if keeps_journal and queue is None else None
    if data is not None and broker is not None:
        gate = OrderGate(
            broker,
            data,
            journal,
            limits,
            ask if queue is None else None,
            standing=standing,
            on_auto_approve=on_auto_approve,
            halt_path=halt_path(),
            playbook=playbook_name,
            queue=queue,
            # always there, so a [reviewer] turned on in the web UI applies to this session
            reviewer=Reviewer(
                model=(reviewer_model or "").strip() or None,
                playbook_text=playbook.persona if playbook is not None else None,
                meter=meter,
            ),
            desk=team.name if team else None,
        )
        gate.sync()  # snapshot opening equity and pick up orders that filled while away
    registry = build_registry(data, broker, gate, source)
    if keeps_journal:
        registry.register_all(results_tools(journal))
    if data is not None:
        registry.register_all(
            backtest_tools(data, limits, journal if keeps_journal else None, playbook_name)
        )
    if skills:
        registry.register_all(skill_tools(skills))
    registry.register_all(mcp_tools())
    every_tool = registry  # what a desk's specialists pick their read-only tools from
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
    gateway = MeteredGateway(AisuiteGateway(), meter, surface_for(source))
    handler = journaling(journal, model, on_event)
    prompt = system_prompt(DEFAULT_SYSTEM_PROMPT, playbook, skills)
    consults = None
    if team is not None:
        consults = Consults(
            team,
            gateway,
            every_tool,
            model,
            token_budget=token_budget,
            on_event=handler,
            skills=system_prompt("", None, skills).strip(),
        )
        registry.register_all(consults.tools())
        prompt += "\n\n" + lead_prompt(team, model, consults.max_per_turn)
    engine = Engine(
        gateway,
        registry,
        # Unattended, nobody can answer a prompt, so other trade tools (cancel) are refused.
        TierPolicy(approver=approver if queue is None else None, gate_approved=GATE_APPROVED),
        token_budget=token_budget,
        on_event=handler,
    )
    session = Session(model=model, system_prompt=prompt)
    if consults is not None:
        consults.session = session  # specialists' tokens count against this session's budget
    return Desk(engine, session, gate, model, playbook, data, broker, standing, team)


def chat(
    model: str | None,
    data_ref: str | None,
    data_dir: str | None,
    paper_state: str | None,
    risk_config: str | None = None,
    journal_path: str | None = None,
    broker_ref: str = DEFAULT_BROKER,
    playbook_name: str | None = None,
    token_budget: int = DEFAULT_TOKEN_BUDGET,
    reviewer_model: str | None = None,
    desk_name: str | None = None,
) -> int:
    journal = Journal(journal_path or ":memory:")
    try:
        desk = build_desk(
            model=model,
            playbook_name=playbook_name,
            data_ref=data_ref,
            data_dir=data_dir,
            paper_state=paper_state,
            risk_config=risk_config,
            journal=journal,
            keeps_journal=bool(journal_path),
            broker_ref=broker_ref,
            token_budget=token_budget,
            reviewer_model=reviewer_model,
            desk_name=desk_name,
        )
    except SetupError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    engine, session, gate, model = desk.engine, desk.session, desk.gate, desk.model
    data, broker, playbook, standing = desk.data, desk.broker, desk.playbook, desk.standing
    feed = (data_ref or "data") if data is not None else "no data"
    account = broker.account().account_ref if broker is not None else "no broker"
    if playbook is not None:
        account += f" · {playbook.name} playbook"
    print(f"opentrader {__version__} · {model} · {feed} · {account} · type 'exit' to quit")
    key = missing_key(model)
    if key:
        print(f"{key} is not set, so {model} can't answer: run `opentrader setup` to pick a model")
    if desk.team is not None:
        roles = ", ".join(f"{r.name} on {r.model or model}" for r in desk.team.roles)
        print(f"{desk.team.name} desk: you talk to the lead, who can ask its {roles}")
    if gate is not None and gate.reviewer is not None:
        on = gate.reviewer.model_for(gate.risk.limits.reviewer_model)
        if on:
            mode = gate.risk.limits.reviewer_mode
            print(f"reviewer {on} reads each ticket first ({mode} mode)")
    if halt_path().exists():
        print("trading is halted; run `opentrader resume` to allow orders again")
    rules = standing.active() if standing is not None else []
    if rules and gate is not None:
        noun = "rule approves" if len(rules) == 1 else "rules approve"
        print(
            f"{len(rules)} standing {noun} some paper orders without asking; see `opentrader rules`"
        )
    waiting = Inbox(journal).pending(datetime.now(UTC)) if journal_path else []
    if waiting:
        noun = "ticket waits" if len(waiting) == 1 else "tickets wait"
        print(f"{len(waiting)} {noun} for your approval; see `opentrader inbox`")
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
            print(f"error: {explain_error(exc, model, SETUP_INSTEAD)}", file=sys.stderr)
            continue
        if gate is not None:
            for order in gate.sync():
                note = sync_note(order)
                if note:
                    print(f"  · {note}", file=sys.stderr)
        print(f"\nopentrader> {result.text}")
        if result.stop_reason == "token_budget":
            return 0


def _whole_number(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a whole number") from None
    if value < 0:
        raise argparse.ArgumentTypeError("must be zero or more")
    return value


def _find_connector(
    connectors: ConnectorRegistry, ref: str, out: Callable[[str], None] | None = None
) -> tuple[ConnectorRef, Any] | None:
    try:
        parsed = ConnectorRef.parse(ref)
        return parsed, connectors.get(parsed.connector)
    except (ValueError, ConnectorError) as exc:
        if out is None:
            print(f"error: {exc}", file=sys.stderr)
        else:
            out(f"  error: {exc}")
        return None


def _pass_interval(text: str) -> int:
    seconds = _whole_number(text)
    # jobs and the brief start within 30 minutes of their time or not at all
    if seconds > LATE_START.total_seconds():
        raise argparse.ArgumentTypeError("at most 1800 seconds, or jobs could miss their time")
    return seconds


def _ask(field: AuthField) -> str:
    if field.help:
        print(f"  {field.label}: {field.help}")
    prompt = f"  {field.label}{'' if field.required else ' (optional, Enter to skip)'}: "
    return (getpass.getpass(prompt) if field.secret else input(prompt)).strip()


def _usage(parsed: ConnectorRef, connector: Any) -> str:
    ports = connector.descriptor.ports
    if ports == {Port.NOTIFIER}:
        return (
            f'a [[notify]] entry with ref = "{parsed}" in automation.toml, then '
            f"`opentrader notify test {parsed}`"
        )
    if Port.SIGNALS in ports:
        return f"`opentrader chats {parsed}` to find chat ids, then a [[sources]] entry for it"
    flag = "--broker" if Port.BROKER in ports else "--data"
    return f"opentrader chat {flag} {parsed}"


def connect(ref: str, check: bool = True) -> int:
    """Ask for a connector's credentials, check them, and save them to the OS keychain."""
    found = _find_connector(connector_registry(), ref)
    if found is None:
        return 2
    parsed, connector = found
    desc = connector.descriptor
    mode = ref_mode(parsed)
    if mode not in desc.modes:
        print(f"error: {desc.title} has no {mode} mode", file=sys.stderr)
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
        print(f"Get these from {desc.docs_url}")
    store = store_name()
    if store == "the OS keychain":
        print("Values go to your OS keychain, not a file. The agent never sees them.")
    else:
        print(f"Values go to {store}, encrypted. The agent never sees them.")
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
            result = connector.validate(values, mode, account=parsed.account or "default")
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
    print(f"Saved {len(written)} values to {store} (service 'opentrader').")
    if desc.oauth and oauth.forget_token(desc.id, parsed.account):
        print(f"These keys replace the {desc.title} sign-in {parsed} had.")
    if desc.oauth and oauth.has_token(desc.id, parsed.account):
        print(
            f"error: the {desc.title} sign-in for {parsed} couldn't be removed, and it wins "
            f"over keys; run `opentrader disconnect {parsed}`, then connect again",
            file=sys.stderr,
        )
        return 1
    for _field, source in credential_sources(desc, parsed.account):
        if source not in (None, "keychain"):
            print(f"note: {source} is set in your environment and wins over the keychain")
    print(f"Use it with: {_usage(parsed, connector)}")
    return 0


def live_enabled(ref: str, journal_path: str) -> bool:
    """Whether `opentrader live enable` is on for this ref, in this journal."""
    if not journal_path or not is_live_ref(ref):
        return False
    return LiveAccounts(Journal(journal_path)).get(ref) is not None


def connect_oauth(
    ref: str,
    journal_path: str = "",
    paste: bool = False,
    port: int = oauth.DEFAULT_PORT,
    open_browser: Callable[[str], Any] | None = None,
) -> int:
    """Connect an account by signing in at the broker, through the operator's OAuth app: a
    browser goes to the sign-in page and back to 127.0.0.1:<port>, or (`--paste`) the user
    pastes the address it landed on."""
    found = _find_connector(connector_registry(), ref)
    if found is None:
        return 2
    parsed, connector = found
    desc = connector.descriptor
    app = oauth.oauth_app(desc.id)
    if not desc.oauth or app is None:
        why = oauth.no_app(desc.title, desc.id) if desc.oauth else f"{desc.title} has no sign-in"
        print(f"error: {why}; or connect with keys: `opentrader connect {parsed}`", file=sys.stderr)
        return 2
    try:
        require_keychain()
    except KeychainUnavailableError as exc:
        print(f"error: {exc}; the sign-in is saved there", file=sys.stderr)
        return 1
    if not (1 if paste else 0) <= port <= 65535:  # 0, any free port: for tests, unregistered
        print(f"error: --oauth-port must be 1 to 65535, not {port}", file=sys.stderr)
        return 2
    mode = ref_mode(parsed)
    flows = oauth.Flows()
    callback = None
    if not paste:
        try:
            callback = oauth.LoopbackCallback(port)
        except OSError as exc:
            print(
                f"error: can't listen on 127.0.0.1:{port} ({exc.strerror or exc}); try --paste",
                file=sys.stderr,
            )
            return 1
    redirect = callback.redirect_uri if callback else f"http://127.0.0.1:{port}/callback"
    try:
        url = oauth.begin(
            connector,
            parsed,
            mode,
            app,
            redirect,
            flows,
            live_enabled=live_enabled(str(parsed), journal_path),
        )
    except oauth.OAuthError as exc:
        if callback is not None:
            callback.close()
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"Connecting {desc.title} as {parsed} ({mode}). Sign in and allow access at:\n")
    print(f"  {url}\n")
    got: dict[str, str] | None
    if callback is None:
        print("The browser then goes to 127.0.0.1 and may show an error page; that's expected.")
        try:
            pasted = input("Paste the whole address from the browser's address bar: ")
        except (EOFError, KeyboardInterrupt):
            print("\ncancelled; nothing was saved")
            return 1
        code, state = oauth.code_from(pasted)
        if oauth.is_bare_code(pasted):
            state = flows.only()  # the code alone, as the user copied it: this sign-in's
        got = {"code": code, "state": state}
    else:
        if open_browser is None:
            import webbrowser

            open_browser = webbrowser.open
        try:
            open_browser(url)
        except Exception:
            pass
        print(f"Waiting up to {oauth.FLOW_SECONDS // 60} minutes for the browser (Ctrl-C stops).")
        try:
            got = callback.wait(flows.only())
        except KeyboardInterrupt:
            print("\ncancelled; nothing was saved")
            return 1
        if got is None:
            print("error: no sign-in came back in time; nothing was saved", file=sys.stderr)
            return 1
    try:
        _, identity = oauth.finish(
            connector,
            app,
            flows,
            got.get("state", ""),
            got.get("code", ""),
            error=got.get("error_description") or got.get("error", ""),
        )
    except (oauth.OAuthError, KeychainUnavailableError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(
        f"Connected: {identity}. The sign-in is saved to {store_name()}; the agent never sees it."
    )
    print(f"Use it with: {_usage(parsed, connector)}")
    return 0


def connect_oauth_app(connector_id: str) -> int:
    """The operator saves the OAuth app's client id and secret, once."""
    found = _find_connector(connector_registry(), connector_id)
    if found is None:
        return 2
    _, connector = found
    desc = connector.descriptor
    if not desc.oauth:
        print(f"error: {desc.title} has no sign-in", file=sys.stderr)
        return 2
    try:
        backend = require_keychain()
        client_id = input(f"  {desc.title} OAuth client id: ").strip()
        secret = getpass.getpass(f"  {desc.title} OAuth client secret: ").strip()
    except KeychainUnavailableError as exc:
        id_env, secret_env = oauth.app_env_names(desc.id)
        print(f"error: {exc}; set {id_env} and {secret_env} instead", file=sys.stderr)
        return 1
    except (EOFError, KeyboardInterrupt):
        print("\ncancelled; nothing was saved")
        return 1
    if not client_id or not secret:
        print("error: both are required; nothing was saved", file=sys.stderr)
        return 2
    oauth.save_app(desc.id, oauth.OAuthApp(client_id, secret), backend=backend)
    print(f"Saved the {desc.title} OAuth app to {store_name(backend)}.")
    print(f"Users connect with `opentrader connect {desc.id}:paper --oauth` or in Settings.")
    return 0


def disconnect(ref: str) -> int:
    found = _find_connector(connector_registry(), ref)
    if found is None:
        return 2
    parsed, connector = found
    status = 0
    try:
        removed = forget_credentials(connector.descriptor, parsed.account)
    except KeychainUnavailableError as exc:
        print(f"error: {exc}", file=sys.stderr)
        status = 1
    else:
        if removed:
            print(f"Removed {len(removed)} saved values for {parsed} from {store_name()}.")
            if connector.descriptor.oauth and any(u.endswith(":oauth_token") for u in removed):
                print(
                    f"To revoke the sign-in at {connector.descriptor.title} too, remove the app "
                    "from your account's connected apps there."
                )
        else:
            print(f"Nothing was saved for {parsed} in {store_name()}.")
    # state a connector keeps outside the keychain, such as a login file: removed even when
    # the keys came from the environment and there is no keychain
    forget = getattr(connector, "forget", None)
    if forget is not None:
        for line in forget(parsed.account or "default"):
            print(line)
    return status


def _load_mcp() -> list[Any] | None:
    path = mcp_path()
    try:
        servers = load_mcp_config(path)
    except McpConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return None
    if not servers:
        print(f"No MCP servers in {path}. Add one like this:\n")
        print(MCP_EXAMPLE)
    return servers


MCP_EXAMPLE = """\
[servers.research]
command = "uvx"                      # or url = "https://.../mcp"
args = ["some-mcp-server"]
env = { API_KEY = "${API_KEY}" }     # then: opentrader mcp secret research API_KEY
tiers = { search_news = "read" }     # tools without a tier ask before every call"""


def list_mcp() -> int:
    """Start every server in mcp.toml and show its tools and the tier each one runs at."""
    servers = _load_mcp()
    if not servers:
        return 0 if servers is not None else 2
    print(f"MCP servers in {mcp_path()}")
    bridge = McpBridge(servers, log_dir=home() / "logs").start()
    try:
        skipped = bridge.skipped()
        failed = 0
        for name, state in bridge.states.items():
            where = state.config.command or state.config.url
            print(f"\n{name} ({state.config.transport}: {where})")
            if state.error:
                failed += 1
                print(f"  off: {state.error}")
                continue
            _print_mcp_tools(bridge, name, skipped)
        print(
            "\nSet a tool's tier under its server, such as "
            'tiers = { search_news = "read" }. Tiers: read, analyze, notify, trade.\n'
            "A tool that can place orders or move money anywhere should stay trade."
        )
        return 1 if failed else 0
    finally:
        bridge.close()


def _print_mcp_tools(bridge: McpBridge, name: str, skipped: dict[str, list[str]]) -> None:
    state = bridge.states[name]
    tools = {t.__name__: t for t in bridge.tools() if t.server == name}
    for info in state.tools:
        full = f"{name}__{info['name']}"
        if full in tools:
            tier = state.config.tier_for(info["name"], info["read_only_hint"])
            note = "asks every time" if tier is Tier.TRADE else "runs without asking"
            if tier is Tier.TRADE and info["read_only_hint"]:
                note += "; the server says it only reads"
            print(f"  {full:<40} {tier.value:<8} {note}")
        elif info["name"] in skipped.get(name, []):
            print(f"  {info['name']:<40} skipped: the name has characters tools cannot use")
        elif state.config.read_only and not info["read_only_hint"]:
            print(
                f"  {info['name']:<40} hidden: read_only is on and the server does not say "
                "it only reads"
            )
        else:
            print(f"  {info['name']:<40} not in this server's tools list")


# Servers `opentrader mcp add` knows. Each starts read-only: tools that could place orders or
# move money stay hidden, since they would bypass opentrader's risk checks and journal.
MCP_PRESETS: dict[str, tuple[str, str]] = {
    "robinhood": (
        "Robinhood's trading MCP server (official; signs in with your Robinhood login)",
        """[servers.robinhood]
url = "https://agent.robinhood.com/mcp/trading"
oauth = true        # sign in with: opentrader mcp login robinhood
read_only = true    # only tools Robinhood marks read-only (account, positions, quotes, ...)
# Order tools stay hidden: they trade real money in your Robinhood agentic account and skip
# opentrader's risk checks and journal. Keep "Trade approvals" on in the Robinhood app.""",
    ),
}


def mcp_add(preset: str) -> int:
    """Add a known server to mcp.toml."""
    if preset not in MCP_PRESETS:
        known = ", ".join(sorted(MCP_PRESETS))
        print(f"error: no preset {preset!r} (known: {known})", file=sys.stderr)
        return 2
    path = mcp_path()
    servers = _load_mcp_quiet(path)
    if servers is None:
        return 2
    if any(s.name == preset for s in servers):
        print(f"{preset} is already in {path}.")
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        old = path.read_text(encoding="utf-8") if path.exists() else ""
        sep = "" if not old else ("\n" if old.endswith("\n") else "\n\n")
        path.write_text(old + sep + MCP_PRESETS[preset][1] + "\n", encoding="utf-8")
        print(f"Added {MCP_PRESETS[preset][0]} to {path}.")
    match = next(s for s in load_mcp_config(path) if s.name == preset)
    if match.oauth:
        print(f"Next: opentrader mcp login {preset}")
    return 0


def _load_mcp_quiet(path: Path) -> list[Any] | None:
    try:
        return load_mcp_config(path)
    except McpConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return None


def _open_sign_in(url: str) -> None:
    import webbrowser

    print("Opening the sign-in page in your browser. If it does not open, visit:\n")
    print(f"  {url}\n")
    print(f"Waiting up to {LOGIN_TIMEOUT / 60:.0f} minutes for you to finish signing in...")
    try:
        webbrowser.open(url)
    except Exception:
        pass


def mcp_login(server: str, logout: bool = False) -> int:
    """Sign in to an oauth MCP server in the browser (or forget its sign-in)."""
    servers = _load_mcp()
    if servers is None:
        return 2
    match = next((s for s in servers if s.name == server), None)
    if match is None:
        print(f"error: no server {server!r} in {mcp_path()}", file=sys.stderr)
        return 2
    if not match.oauth:
        print(f"error: {server} does not use oauth = true", file=sys.stderr)
        return 2
    store = KeychainOAuthStore()
    if logout:
        if store.delete(server):
            print(f"Signed out of {server}; its tokens were removed from the OS keychain.")
        else:
            print(f"Nothing was saved for {server}.")
        return 0
    try:
        require_keychain()
    except KeychainUnavailableError as exc:
        print(f"error: {exc}; the sign-in has to be saved there", file=sys.stderr)
        return 1
    store.delete(server)  # a fresh sign-in, not a refresh of an old one
    bridge = McpBridge(
        [match],
        log_dir=home() / "logs",
        oauth_store=store,
        login=_open_sign_in,
        connect_timeout=LOGIN_TIMEOUT + 30,
    ).start()
    try:
        if bridge.errors():
            print(f"error: {bridge.errors()[server]}", file=sys.stderr)
            return 1
        print(f"\nSigned in to {server}. Its tools:")
        _print_mcp_tools(bridge, server, bridge.skipped())
        return 0
    finally:
        bridge.close()


def mcp_secret(server: str, name: str, delete: bool = False) -> int:
    """Save (or remove) a ${NAME} secret for one MCP server in the OS keychain."""
    servers = _load_mcp()
    if servers is None:
        return 2
    match = next((s for s in servers if s.name == server), None)
    if match is None:
        print(f"error: no server {server!r} in {mcp_path()}", file=sys.stderr)
        return 2
    if name not in match.secret_names():
        listed = ", ".join(match.secret_names()) or "none"
        print(f"error: {server} does not use ${{{name}}} (its secrets: {listed})", file=sys.stderr)
        return 2
    try:
        keychain = require_keychain()
    except KeychainUnavailableError as exc:
        print(f"error: {exc}; set it in the environment instead", file=sys.stderr)
        return 1
    user = secret_keychain_user(server, name)
    if delete:
        try:
            keychain.delete_password(KEYRING_SERVICE, user)
        except Exception:
            print(f"Nothing was saved for {server} {name}.")
            return 0
        print(f"Removed {server} {name} from the OS keychain.")
        return 0
    value = getpass.getpass(f"{name} for {server} (hidden): ").strip()
    if not value:
        print("Nothing entered; nothing saved.")
        return 1
    try:
        keychain.set_password(KEYRING_SERVICE, user, value)
    except Exception as exc:
        print(f"error: could not write to the OS keychain: {exc}", file=sys.stderr)
        return 1
    print(f"Saved {name} for {server} in the OS keychain.")
    _, source = find_secret(server, name, os.environ, None)
    if source:
        print(f"note: {source} is set in the environment and is used instead.")
    return 0


def mcp_call(server: str, tool_name: str, arguments: str) -> int:
    """Run one MCP tool by hand, to see what the agent would get."""
    try:
        args = json.loads(arguments or "{}")
    except json.JSONDecodeError as exc:
        print(f"error: arguments must be a JSON object: {exc}", file=sys.stderr)
        return 2
    if not isinstance(args, dict):
        print("error: arguments must be a JSON object", file=sys.stderr)
        return 2
    servers = _load_mcp()
    if servers is None:
        return 2
    match = [s for s in servers if s.name == server]
    if not match:
        print(f"error: no server {server!r} in {mcp_path()}", file=sys.stderr)
        return 2
    bridge = McpBridge(match, log_dir=home() / "logs").start()
    try:
        if bridge.errors():
            print(f"error: {server} is off: {bridge.errors()[server]}", file=sys.stderr)
            return 1
        print(bridge.call(server, tool_name, args))
        return 0
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        bridge.close()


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


def _key_source(field: AuthField, source: str | None) -> str:
    """Where a credential is read from, in words. Never its value."""
    if source == "keychain":
        return f"from {store_name()}"
    if source:
        return f"from {source}"
    return "not set" + ("" if field.required else " (optional)")


def check_connector(
    connectors: ConnectorRegistry, ref: str, out: Callable[[str], None] = print
) -> bool:
    """Show where each credential comes from (never the value) and make one real call."""
    found = _find_connector(connectors, ref, None if out is print else out)
    if found is None:
        return False
    parsed, connector = found
    desc = connector.descriptor
    out(f"{parsed} ({desc.title}: {_ports(connector)})")
    for field, source in credential_sources(desc, parsed.account):
        out(f"  {field.label}: {_key_source(field, source)}")
    try:
        creds = resolve_credentials(desc, parsed.account)
    except MissingCredentialsError as exc:
        labels = ", ".join(f.label for f in exc.fields)
        names = ", ".join(env_names(desc.id, parsed.account, f)[-1] for f in exc.fields)
        out(f"  check: skipped, missing {labels}")
        out(f"  run `opentrader connect {parsed}` or set {names}")
        return False
    try:
        # a check never asks for anything (a login code, say); connect is where that happens
        result = connector.validate(
            creds, ref_mode(parsed), account=parsed.account or "default", interactive=False
        )
    except Exception as exc:
        out(f"  check: failed, {type(exc).__name__}: {exc}")
        return False
    if not result.ok:
        out(f"  check: failed, {result.error}")
        return False
    out(f"  check: ok, {result.identity or 'connected'}")
    return True


def key_status(refs: Sequence[str]) -> list[tuple[str, str, str]]:
    """For each connector ref, every credential it takes and where it's read from: (ref,
    field, where). Never a value. Then each model provider's API key: set or not."""
    from .surfaces.chat import PROVIDER_KEYS as MODEL_KEYS

    connectors = connector_registry()
    rows = []
    for ref in dict.fromkeys(r for r in refs if r):
        try:
            parsed = ConnectorRef.parse(ref)
            desc = connectors.get(parsed.connector).descriptor
        except (ValueError, ConnectorError) as exc:
            rows.append((ref, "", f"not installed: {exc}"))
            continue
        if not desc.auth_fields:
            rows.append((str(parsed), "", "needs no keys"))
        for field, source in credential_sources(desc, parsed.account):
            rows.append((str(parsed), field.label, _key_source(field, source)))
    for provider, name in MODEL_KEYS.items():
        rows.append((f"{provider} models", name, "set" if os.environ.get(name) else "not set"))
    return rows


def check_connectors(refs: list[str]) -> int:
    connectors = connector_registry()
    results = [check_connector(connectors, ref) for ref in refs]
    return 0 if all(results) else 1


PROVIDER_KEYS = {"anthropic": "ANTHROPIC_API_KEY", "openai": "OPENAI_API_KEY"}


class Checkup:
    """Collects doctor results: ok, warn (works, but worth knowing) or fail, and notes
    between them. `echo` prints each as it comes (the terminal); the web UI keeps `lines`."""

    def __init__(self, echo: Callable[[str], None] | None = print) -> None:
        self.failed = 0
        self.echo = echo
        self.lines: list[tuple[str, str]] = []  # (ok, warn, fail or note; text)

    def ok(self, what: str) -> None:
        self._add("ok", what, f"  ok    {what}")

    def warn(self, what: str) -> None:
        self._add("warn", what, f"  warn  {what}")

    def fail(self, what: str) -> None:
        self.failed += 1
        self._add("fail", what, f"  FAIL  {what}")

    def note(self, text: str) -> None:
        self._add("note", text, text)

    def _add(self, level: str, what: str, line: str) -> None:
        self.lines.append((level, what))
        if self.echo is not None:
            self.echo(line)


def _doctor_model(model: str, check: Checkup, gateway: Any = None) -> None:
    """One real model call with one tool: proves the key works and that the model calls
    tools, which it must do to propose an order."""

    @tool(Tier.READ)
    def ping(reply: str) -> str:
        """Answer a health check.

        Args:
            reply: Any short word.
        """
        return reply

    tools = ToolRegistry()
    tools.register(ping)
    messages = [
        {"role": "system", "content": "You are being health-checked. Use the tool you are given."},
        {"role": "user", "content": "Call the ping tool with reply set to ok."},
    ]
    try:
        turn = (gateway or AisuiteGateway()).complete(
            model=model, messages=messages, tools=tools.schemas()
        )
    except Exception as exc:
        check.fail(f"model {model}: {type(exc).__name__}: {exc}")
        key = PROVIDER_KEYS.get(model.split(":", 1)[0])
        if key and not os.environ.get(key):
            check.note(f"        {key} is not set")
        return
    used = f" ({turn.usage.input_tokens + turn.usage.output_tokens} tokens)" if turn.usage else ""
    if any(c.name == "ping" for c in turn.tool_calls):
        check.ok(f"model {model} answered and called a tool{used}")
    else:
        check.warn(
            f"model {model} answered without calling the tool{used}; it may describe trades "
            "instead of proposing them, so try a larger model"
        )


def _doctor_reviewer(
    model: str,
    check: Checkup,
    gateway: Any = None,
    timeout: int = 0,
) -> None:
    """One small call to the reviewer model: does it answer in time with a verdict?"""
    review = Reviewer(gateway).health_check(model, timeout)
    took = f" ({review.seconds:.1f}s)"
    if review.error:
        check.fail(f"reviewer {model}: {review.error}")
    elif review.verdict == "unavailable":
        check.warn(
            f"reviewer {model} answered without a verdict it can read{took}; every ticket "
            "would show the reviewer as unavailable, so try another model"
        )
    else:
        check.ok(f"reviewer {model} answered with a verdict{took}")


def _doctor_desk(
    team: DeskConfig, lead: str, check: Checkup, skip_model: bool, gateway: Any = None
) -> None:
    """A desk's file, its playbook, and one call to each role's model (each model once)."""
    check.note(f"desk {team.name} ({team.source}): lead on {lead}")
    if team.playbook and team.playbook not in load_library(home()).playbooks:
        check.fail(f"desk {team.name} uses playbook {team.playbook}, which isn't installed")
    checked = {lead}
    for role in team.roles:
        model = role.model or lead
        tools = ", ".join(role.tools) or "no tools"
        if skip_model:
            check.note(f"role {role.name} on {model}: skipped ({tools})")
        elif model in checked:
            check.ok(f"role {role.name} on {model}, checked above ({tools})")
        else:
            check.note(f"role {role.name} on {model} ({tools})")
            _doctor_model(model, check, gateway)
            checked.add(model)


def _doctor_usage(journal_path: str | None, check: Checkup) -> UsageMeter | None:
    """usage.toml's caps and this month's use of them; the meter for the checks' own calls,
    or None when there is none (and then the checks make no model calls)."""
    path = usage_path()
    try:
        meter = UsageMeter(Journal(journal_path or ":memory:"), path)
        limits = meter.limits()
        used = meter.month().total.tokens
    except ValueError as exc:
        # hosted (the web UI's checkup), the file is the provider's: not its path or text
        what = (
            "your provider's usage caps can't be read"
            if hosted()
            else f"usage caps in {path} can't be read ({exc})"
        )
        check.fail(f"{what}; every model call is refused until it's fixed")
        return None
    except Exception:
        return None  # the journal check above says why
    if limits.monthly_tokens:
        where = "" if hosted() else f" ({path})"
        text = f"model usage {used:,} of {limits.monthly_tokens:,} tokens this month{where}"
        if used >= limits.monthly_tokens:
            check.fail(f"{text}: the cap is reached, so model calls are refused")
        else:
            check.ok(text)
    else:
        check.ok(f"model usage {used:,} tokens this month, no cap")
    return meter


def _doctor_notify(path: Path, check: Checkup) -> None:
    """Each [[notify]] destination: installed, its keys found, and its connector's own check
    (a Slack webhook's form only; a bot's login; an email server's login). Nothing is sent:
    `opentrader notify test` does that when asked."""
    if not path.exists():
        return
    try:
        config = AutomationConfig.load(path)
    except (ValueError, OSError) as exc:
        check.fail(f"automation file {path}: {exc}")
        return
    if not config.notifiers:
        return
    connectors = connector_registry()
    quiet = check.echo is not print
    for n in config.notifiers:
        check.note(f"notify {n.ref}, to {n.where()}")
        if not check_connector(connectors, n.ref, check.note if quiet else print):
            check.fail(f"notify {n.ref} did not pass its check; nothing is sent there")
            continue
        check.ok(f"notify {n.ref} ready for {describe_alerts(n.alerts)} (no message sent)")


@dataclass(frozen=True)
class UiServer:
    """How `opentrader ui` listens: its flags, or for the doctor their env defaults."""

    host: str = "127.0.0.1"
    port: int = 8700
    tls_cert: str | None = None
    tls_key: str | None = None
    behind_proxy: bool = False
    public_url: str | None = None
    allowed_hosts: tuple[str, ...] = ()
    trusted_proxies: tuple[str, ...] = ()

    @classmethod
    def from_args(cls, args: argparse.Namespace) -> UiServer:
        return cls(
            args.host,
            getattr(args, "port", 8700),
            _path(args.tls_cert),
            _path(args.tls_key),
            bool(args.behind_proxy),
            args.public_url or None,
            tuple(getattr(args, "allowed_host", None) or _env_list("OPENTRADER_ALLOWED_HOSTS")),
            tuple(getattr(args, "trusted_proxy", None) or _env_list("OPENTRADER_TRUSTED_PROXY")),
        )

    @classmethod
    def from_env(cls) -> UiServer:
        env = os.environ
        return cls(
            env.get("OPENTRADER_UI_HOST") or "127.0.0.1",
            8700,
            env.get("OPENTRADER_TLS_CERT") or None,
            env.get("OPENTRADER_TLS_KEY") or None,
            env.get("OPENTRADER_BEHIND_PROXY", "").lower() in ("1", "true", "yes"),
            env.get("OPENTRADER_PUBLIC_URL") or None,
            _env_list("OPENTRADER_ALLOWED_HOSTS"),
            _env_list("OPENTRADER_TRUSTED_PROXY"),
        )

    def remote(self) -> bool:
        """Remote mode, or a login set up for it: what the doctor checks for."""
        from .surfaces.remote import LOGIN_FILE, is_loopback

        flags = self.tls_cert or self.tls_key or self.behind_proxy or self.public_url
        return bool(flags) or not is_loopback(self.host) or (home() / LOGIN_FILE).exists()

    def plan(self) -> Any:
        from .surfaces.remote import login_problem, server_plan

        return server_plan(
            self.host,
            self.port,
            tls_cert=self.tls_cert,
            tls_key=self.tls_key,
            behind_proxy=self.behind_proxy,
            public_url=self.public_url,
            allowed_hosts=self.allowed_hosts,
            trusted_proxies=self.trusted_proxies,
            login_ready=lambda: login_problem(home()),
        )


def _env_list(name: str) -> tuple[str, ...]:
    """A comma-separated environment variable, such as OPENTRADER_TRUSTED_PROXY."""
    return tuple(part.strip() for part in os.environ.get(name, "").split(",") if part.strip())


def _doctor_secrets(check: Checkup, remote: bool) -> bool:
    """Where saved keys go: the OS keychain, or the encrypted file (its key and its
    permissions). True when keys can be saved and read there."""
    from .connectors.credentials import _keyring
    from .connectors.secretfile import KEY_ENV, KEY_FILE_ENV, SECRETS_ENV, FileSecrets, choice

    picked = choice()
    if picked not in ("auto", "file", "keyring"):
        check.warn(f"{SECRETS_ENV}={os.environ[SECRETS_ENV]!r} isn't file or keyring; read as auto")
    backend = _keyring()
    if isinstance(backend, FileSecrets):
        from .surfaces.remote import file_mode

        mode = file_mode(backend.path)
        try:
            backend.ready()
        except KeychainUnavailableError as exc:
            say = check.fail if remote or mode else check.warn
            say(f"secrets: {exc}")
            if not remote:
                check.note("        connector keys must come from environment variables")
            return False
        if mode is not None and MODES_APPLY and mode != "0600":
            check.fail(f"secrets file {backend.path} is {mode}; run `chmod 600 {backend.path}`")
            return False
        key_file = os.environ.get(KEY_FILE_ENV) if not os.environ.get(KEY_ENV) else None
        if key_file and Path(key_file).expanduser().resolve().is_relative_to(home().resolve()):
            # a backup or a copy of the volume would hold the secrets and their key together
            check.fail(
                f"secrets key file {key_file} is inside {home()}, beside the secrets it opens; "
                "keep it elsewhere (a Docker or systemd secret)"
            )
            return False
        held = f", {_plural(backend.count(), 'entry', 'entries')}" if mode else ", empty so far"
        check.ok(f"secrets in {backend.describe()}{held}")
        return True
    try:
        require_keychain()
        check.ok("OS keychain available for saved keys")
        return True
    except KeychainUnavailableError as exc:
        (check.fail if remote else check.warn)(
            f"{exc}; connector keys must come from environment variables"
        )
        return False


def _plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def _doctor_remote(server: UiServer, check: Checkup, store_ok: bool) -> None:
    """The UI on your own server: the login and its two-factor secret, the files'
    permissions, the TLS certificate and the public URL, and whether `opentrader ui` would
    start with these settings."""
    from .surfaces.remote import LOGIN_FILE, SESSIONS_FILE, file_mode, login_status

    check.note(f"ui on your own server ({server.host})")
    status = login_status(home(), require_keychain if store_ok else None)
    if status.login is None:
        check.fail(f"ui login: {status.problem}; run `opentrader ui login setup`")
    else:
        check.ok(f"ui login for {status.login.username}, set up {status.login.created[:10]}")
        if status.secret_found is False or not store_ok:
            more = f" ({status.extra[0]})" if status.extra else ""
            check.fail(f"ui two-factor secret not found in {status.login.kept_in}{more}")
    for name in (LOGIN_FILE, SESSIONS_FILE):
        mode = file_mode(home() / name)
        if mode is None:
            continue
        if not MODES_APPLY:
            check.ok(f"{name} is in your user folder (Windows has no file modes to check)")
        elif mode == "0600":
            check.ok(f"{name} is 0600")
        else:
            check.fail(f"{home() / name} is {mode}; run `chmod 600 {home() / name}`")
    if server.public_url:
        if server.public_url.startswith("https://"):
            check.ok(f"public URL {server.public_url}")
        else:
            check.fail(f"public URL {server.public_url} isn't https://")
    if server.tls_cert:
        _doctor_cert(server.tls_cert, server.tls_key, check)
    _, problems = server.plan()
    for text in problems:
        if "login" not in text:  # said above
            check.fail(f"ui wouldn't start: {text}")


CERT_WARN_DAYS = 14


def _doctor_cert(cert: str, key: str | None, check: Checkup) -> None:
    """The TLS certificate: readable, and not expired or expiring within 14 days."""
    import ssl

    from cryptography import x509

    try:
        data = Path(cert).read_bytes()
        parsed = x509.load_pem_x509_certificate(data)
    except (OSError, ValueError) as exc:
        check.fail(f"tls certificate {cert} can't be read: {exc}")
        return
    ends = parsed.not_valid_after_utc
    days = (ends - datetime.now(UTC)).total_seconds() / 86400
    if days < 0:
        check.fail(f"tls certificate {cert} expired on {ends:%Y-%m-%d}")
    elif days < CERT_WARN_DAYS:
        check.fail(f"tls certificate {cert} expires in {days:.0f} days ({ends:%Y-%m-%d}); renew it")
    else:
        check.ok(f"tls certificate {cert}, good until {ends:%Y-%m-%d}")
    if key:
        from .surfaces.web import tls_context

        try:
            tls_context(cert, key)
        except (OSError, ssl.SSLError) as exc:
            check.fail(f"tls key {key} doesn't go with the certificate, or can't be read: {exc}")


def doctor(
    model: str | None,
    data_ref: str | None,
    data_dir: str | None,
    broker_ref: str,
    risk_config: str | None,
    journal_path: str | None,
    symbol: str = "SPY",
    skip_model: bool = False,
    paper_state: str | None = None,
    check: Checkup | None = None,
    reviewer_model: str | None = None,
    desk_name: str | None = None,
    automation: str | None = None,
    server: UiServer | None = None,
) -> int:
    """Check every piece a chat needs, with real calls, before money depends on it. The
    web UI passes a quiet `check` and reads its lines. `reviewer_model` is `--reviewer`'s
    model, in place of risk.toml's [reviewer] one. `desk_name` (`--desk`) also checks the
    desk's file and each of its roles' models. `automation` (`--config`) is the file whose
    [[notify]] destinations are checked, without sending them anything. `server` is how
    `opentrader ui` is run; on your own server (remote mode, or once a login is set up) the
    login, TLS certificate, public URL and file permissions are checked too."""
    check = check or Checkup()
    check.note("opentrader doctor")
    limits = RiskLimits()
    try:
        limits = RiskLimits.load(Path(risk_config) if risk_config else None)
        exists = risk_config and Path(risk_config).exists()
        check.ok(f"risk limits from {risk_config if exists else 'defaults (no risk file)'}")
    except (ValueError, OSError) as exc:
        check.fail(f"risk settings in {risk_config}: {exc}")
    if halt_path().exists():
        check.warn("trading is halted; run `opentrader resume` to allow orders")
    server = server or UiServer.from_env()
    store_ok = _doctor_secrets(check, server.remote())
    if server.remote():
        _doctor_remote(server, check, store_ok)
    try:
        if journal_path:
            Journal(journal_path)
        check.ok(f"journal at {journal_path or 'memory (not kept)'}")
    except Exception as exc:
        check.fail(f"journal at {journal_path}: {type(exc).__name__}: {exc}")
    meter = _doctor_usage(journal_path, check)

    check.note(f"broker {broker_ref}")
    quiet = check.echo is not print  # the web UI: every line goes in the checkup
    if not check_connector(connector_registry(), broker_ref, check.note if quiet else print):
        check.fail(f"broker {broker_ref} did not pass its check")
    problems: list[str] | None = [] if quiet else None
    data, broker = open_connectors(data_ref, data_dir, paper_state, broker_ref, problems)
    for text in problems or []:
        check.warn(text)
    if broker is not None:
        try:
            account = broker.account()
            check.ok(
                f"account {account.account_ref}: equity {_money(account.equity)}, "
                f"buying power {_money(account.buying_power)}"
            )
        except Exception as exc:
            check.fail(f"broker account: {type(exc).__name__}: {exc}")
    else:
        check.fail("no broker; chat would run with trading off")
    if data is not None:
        try:
            quote = data.quote(Instrument(symbol.upper()))
            price = quote.last or quote.ask or quote.bid
            ts = quote.ts if quote.ts.tzinfo else quote.ts.replace(tzinfo=UTC)
            age = (datetime.now(UTC) - ts).total_seconds() / 60
            text = f"quote {symbol.upper()} {price}, {age:,.0f} minutes old"
            if getattr(data, "delayed", False):  # a feed that knows its quote was delayed
                text += " (delayed: no live market data subscription)"
            session = MarketCalendar(limits.market_closed_dates).session(datetime.now(UTC))
            if session.open and limits.check_quote_age and age > limits.max_quote_age_minutes:
                check.warn(
                    f"{text}; orders will be blocked while quotes are over "
                    f"{limits.max_quote_age_minutes} minutes old"
                )
            else:
                check.ok(text + ("" if session.open else f" (market closed: {session.reason})"))
        except Exception as exc:
            check.fail(f"quote for {symbol.upper()}: {type(exc).__name__}: {exc}")
    else:
        check.fail("no market data; quotes and trading would be off")

    team = None
    if desk_name:
        try:
            team = desk_library().get(desk_name)
        except DeskError as exc:
            check.fail(str(exc))
    playbook: Playbook | None = None
    if team is not None and team.playbook:
        # the desk's playbook sets the model and tightens the reviewer, as in `chat --desk`
        playbook = load_library(home()).playbooks.get(team.playbook)  # _doctor_desk: missing
        try:
            limits = limits.tightened(playbook.risk) if playbook is not None else limits
        except ValueError as exc:
            check.fail(f"desk {team.name}'s playbook {team.playbook}: {exc}")
    model = (
        model
        or (team.model if team is not None else None)
        or (playbook.model if playbook is not None else None)
        or os.environ.get("OPENTRADER_MODEL")
        or DEFAULT_MODEL
    )
    gateway = None
    if not skip_model and meter is None:
        # no meter, no model calls: the caps can't be read (refusing every call) or the
        # journal they are counted in can't be opened, so a check's call would go uncounted
        check.note("model checks skipped: their calls couldn't be metered (see above)")
        skip_model = True
    if skip_model:
        check.note(f"model {model}: skipped")
    else:
        # the checks' calls count too, under "doctor", the reviewer's as well
        assert meter is not None  # without one the model checks were skipped above
        gateway = MeteredGateway(AisuiteGateway(), meter, "doctor")
        check.note(f"model {model}")
        _doctor_model(model, check, gateway)
    if team is not None:
        _doctor_desk(team, model, check, skip_model, gateway)
    reviewer = reviewer_model or limits.reviewer_model
    if reviewer and skip_model:
        check.note(f"reviewer {reviewer}: skipped")
    elif reviewer:
        check.note(f"reviewer {reviewer} ({limits.reviewer_mode} mode)")
        _doctor_reviewer(reviewer, check, gateway, timeout=limits.reviewer_timeout_seconds)
    if automation:
        _doctor_notify(Path(automation).expanduser(), check)
    if check.failed:
        check.note(f"{check.failed} problem{'s' if check.failed > 1 else ''} found")
        return 1
    check.note("all good")
    return 0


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
    """`opentrader live`: list, turn on or turn off live trading for one account."""
    if not journal_path:
        print(
            "error: live trading is turned on in the journal, which is off; set --journal or "
            "OPENTRADER_JOURNAL",
            file=sys.stderr,
        )
        return 2
    accounts = LiveAccounts(Journal(journal_path))
    if args.live_command == "disable":
        if accounts.disable(args.ref):
            print(f"Live trading is off for {args.ref}; its orders are blocked again.")
        else:
            print(f"Live trading was not on for {args.ref}.")
        return 0
    if args.live_command == "enable":
        return _enable_live(accounts, args)
    found = accounts.all()
    if not found:
        print("Live trading is off for every account; orders on live accounts are blocked.")
        print("Turn it on for one with: opentrader live enable alpaca:live")
        return 0
    for a in found:
        print(f"  {a.describe()}, since {a.enabled_at:%Y-%m-%d %H:%M} UTC")
    print("Turn one off with: opentrader live disable <ref>")
    return 0


def _enable_live(accounts: LiveAccounts, args: argparse.Namespace) -> int:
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
    print("Turning live trading on lets the agent propose orders here. Each order:")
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
        found = accounts.enable(ref, number, max_order, per_day)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"Live trading is on: {found.describe()}.")
    print(f"Turn it off with: opentrader live disable {ref}")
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


def pack_command(args: argparse.Namespace) -> int:
    what = args.pack_command or "list"
    where = home()
    try:
        if what == "list":
            return list_packs(where)
        if what == "remove":
            removed, kept = remove_pack(args.name, where)
            print(f"removed {args.name}: " + (", ".join(removed) or "nothing was left to remove"))
            if kept:
                print(
                    f"kept {', '.join(kept)}: you changed or added files there since the "
                    "install, so they're yours now; delete them yourself if you don't want them"
                )
            return 0
        if what == "export":
            data = export_pack(
                library(),
                desk_library(),
                name=args.name,
                description=args.description or "",
                playbooks=args.playbook or (),
                skills=args.skill or (),
                desk_names=args.desk or (),
            )
            out = Path(args.output or f"{args.name}.zip").expanduser()
            if out.exists() and not args.force:
                print(f"error: {out} exists; --force writes over it", file=sys.stderr)
                return 2
            with read_pack(data, Library(), label=str(out)) as pack:  # as others will see it
                described = pack.describe()
            out.write_bytes(data)  # only once it reads back as a pack
            print("\n".join(described))
            print(f"wrote {out}; anyone can check it with `opentrader pack show {out.name}`")
            return 0
        source = args.source
        data = fetch_pack(source) if "://" in source else Path(source).expanduser().read_bytes()
        with read_pack(data, library(), desk_library(), label=source) as pack:
            print("\n".join(pack.describe()))
            if what == "show":
                return 0
            taken = conflicts(pack, where)
            question = f"install {pack.name}? [y/N] "
            if taken and args.replace:
                question = (
                    f"install {pack.name} over {', '.join(taken)}? What it replaces is deleted "
                    "for good: `pack remove` won't bring it back. [y/N] "
                )
            if not args.yes and not _confirm(question):
                print("nothing installed")
                return 1
            paths = install_pack(pack, where, source=source, replace=args.replace)
    except (PackError, OSError) as exc:
        print(f"error: {safe_error(str(exc))}", file=sys.stderr)
        return 2
    print(f"installed {pack.name} into {where}: {', '.join(paths)}")
    print("`opentrader pack remove " + pack.name + "` takes it out again")
    return 0


def list_packs(where: Path) -> int:
    packs = installed_packs(where)
    if not packs:
        print("no packs installed; `opentrader pack install FILE_OR_LINK` adds one")
        return 0
    for name, e in sorted(packs.items()):
        print(printable(f"  {name}  {e.get('description', '')}"))
        print(
            printable(f"    from {e.get('source', '?')} on {str(e.get('installed_at', ''))[:10]}")
        )
        print(printable(f"    {', '.join(e.get('paths', [])) or '(nothing left)'}"))
    return 0


def list_desks() -> int:
    lib = desk_library()
    if not lib.desks:
        print("no desks installed")
        return 0
    width = max(len(n) for n in lib.desks)
    for desk in sorted(lib.desks.values(), key=lambda d: d.name):
        pad = " " * width
        print(f"  {desk.name:<{width}}  {desk.description}  [{desk.source}]")
        lead = desk.model or "the session's model"
        book = f", {desk.playbook} playbook" if desk.playbook else ""
        print(f"  {pad}  lead trader on {lead}{book}")
        for role in desk.roles:
            model = role.model or "the lead's model"
            print(f"  {pad}  {role.name} on {model}: {role.summary()}")
            print(f"  {pad}    tools: {', '.join(role.tools) or 'none'}")
    print("use one with: opentrader chat --desk <name>")
    print(f"add your own in {home() / 'desks'}/<name>.toml")
    return 0


def consult_words(p: dict[str, Any]) -> str:
    """A `desk_consult` event in words: who was asked what, and what they said."""
    who = f"the {p.get('role', '?')} on {p.get('model', '?')} ({p.get('desk', '?')} desk)"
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


def summarize(event: JournalEvent) -> str:
    p = event.payload
    if event.kind == "proposal":
        i = p["intent"]
        how = f"limit {i['limit_price']}" if i.get("limit_price") else i["order_type"]
        why = f" ({i['rationale']})" if i.get("rationale") else ""
        desk = f" by the {p['desk']} desk" if p.get("desk") else ""
        return f"{i['side']} {i['quantity']} {i['instrument']['symbol']} {how}{_from(i)}{desk}{why}"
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
    if event.kind == "desk_consult":
        return consult_words(p)
    if event.kind == "fill":
        return f"{p['quantity']} at {p['price']}"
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
        book += f", {p['desk']} desk" if p.get("desk") else ""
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
        return f"in the inbox until {str(p.get('expires_at', ''))[:16].replace('T', ' ')} UTC"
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
    desks = results.by_desk()
    if any(name is not None for name in desks):
        print("by desk")
        for name, g in sorted(desks.items(), key=lambda kv: kv[0] or ""):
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
    from .connectors.tools import option_tools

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


# -- unattended runs: signals, jobs and the inbox -------------------------------------------


def automation_path() -> Path:
    return Path(os.environ.get("OPENTRADER_AUTOMATION") or home() / "automation.toml")


def _load_automation(path: Path) -> AutomationConfig | None:
    try:
        return AutomationConfig.load(path)
    except (ValueError, OSError) as exc:
        print(f"error: {path}: {exc}", file=sys.stderr)
        return None


def _need_journal(journal_path: str | None) -> Journal | None:
    if not journal_path:
        print(
            "error: signals, jobs and the inbox live in the journal; set --journal or "
            "OPENTRADER_JOURNAL to a file",
            file=sys.stderr,
        )
        return None
    return Journal(journal_path)


def _describe(item: InboxItem, now: datetime) -> str:
    i = item.intent
    qty = f"{i.quantity.normalize():f}"
    how = limit_words(i) if i.limit_price is not None else i.order_type.value
    est = f", about ${item.est_notional:,.2f}" if item.est_notional is not None else ""
    stops = []
    if i.stop_loss is not None:
        stops.append(f"stop-loss {i.stop_loss}")
    if i.take_profit is not None:
        stops.append(f"take-profit {i.take_profit}")
    what = describe_intent(i)
    line = f"{item.ticket_id}  {i.side.value.upper()} {qty} {what} {how}{est}"
    if stops:
        line += f" ({', '.join(stops)})"
    if i.legs:
        line += f"\n      {describe_legs(i)}" + (f"; {risk_words(i)}" if risk_words(i) else "")
    where = f"from {item.origin}" + (f", {item.playbook} playbook" if item.playbook else "")
    where += f", {item.desk} desk" if item.desk else ""
    if item.status == "pending":
        left = int((item.expires_at - now).total_seconds() // 60)
        when = f"expires in {left // 60}h {left % 60:02d}m" if left >= 60 else f"expires in {left}m"
    else:
        when = item.status + (f": {item.note}" if item.note else "")
    out = f"  {line}\n      {where} · {when}"
    if i.rationale:
        out += f"\n      Why: {i.rationale}"
    if item.review is not None:
        out += f"\n      {item.review.describe()}"
    return out


def show_inbox(journal_path: str | None, everything: bool) -> int:
    journal = _need_journal(journal_path)
    if journal is None:
        return 2
    now = datetime.now(UTC)
    items = Inbox(journal).items(now)
    shown = items if everything else [i for i in items if i.status == "pending"]
    if not shown:
        print("the inbox is empty" if not everything else "nothing has come through the inbox")
        return 0
    print("tickets waiting for your approval" if not everything else "inbox history")
    for item in shown:
        print(_describe(item, now))
    if not everything:
        print("approve with `opentrader inbox approve <ticket>`, or decline it")
    return 0


def _pending(inbox: Inbox, ticket_id: str) -> InboxItem | None:
    item = inbox.get(ticket_id, datetime.now(UTC))
    if item is None:
        print(f"error: no ticket {ticket_id} in the inbox", file=sys.stderr)
    elif item.status != "pending":
        print(f"error: ticket {ticket_id} is {item.status}", file=sys.stderr)
        return None
    return item


def decline_inbox(journal_path: str | None, ticket_id: str) -> int:
    journal = _need_journal(journal_path)
    if journal is None:
        return 2
    inbox = Inbox(journal)
    if _pending(inbox, ticket_id) is None:
        return 1
    if not inbox.decline(ticket_id, "user:local"):
        print(f"error: ticket {ticket_id} is being placed elsewhere", file=sys.stderr)
        return 1
    print(f"declined {ticket_id}")
    return 0


def _inbox_gate(args: argparse.Namespace, journal: Journal, item: InboxItem) -> OrderGate:
    """A gate to place an inbox ticket through, on the account the ticket was made for."""
    desk = build_desk(
        model=None,
        playbook_name=item.playbook,
        data_ref=args.data,
        data_dir=args.data_dir,
        paper_state=_path(args.paper_state),
        risk_config=_path(args.risk),
        journal=journal,
        keeps_journal=True,
        broker_ref=args.broker,
        token_budget=0,
        source="inbox",
        reviewer_model=getattr(args, "reviewer", None),
    )
    gate = desk.gate
    if gate is None:
        raise SetupError("no broker or market data, so the ticket can't be placed")
    account = gate.broker.account().account_ref
    if account != item.intent.account_ref:
        raise SetupError(
            f"ticket {item.ticket_id} is for {item.intent.account_ref}, but --broker "
            f"{args.broker} opened {account}"
        )
    gate.standing = None  # this is the user's own decision, not a rule's
    gate.desk = item.desk  # the placed order's results count for the desk that proposed it
    return gate


def approve_inbox(args: argparse.Namespace, journal_path: str | None) -> int:
    """Re-run the risk checks on fresh prices, show the new ticket, and place it on a yes."""
    journal = _need_journal(journal_path)
    if journal is None:
        return 2
    inbox = Inbox(journal)
    item = _pending(inbox, args.ticket)
    if item is None:
        return 1
    try:
        gate = _inbox_gate(args, journal, item)
    except SetupError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    lost: list[str] = []
    refused: list[str] = []  # not `lost`: a ticket refused here is released for the next try
    if args.yes:

        def approve(ticket: Ticket) -> bool:
            print("\n" + format_ticket(ticket))
            if ticket.mode == "live":
                refused.append("a live order is never approved by --yes; run it without --yes")
                return False
            if ticket.review is not None and ticket.review.needs_human:
                refused.append(
                    f"the reviewer {ticket.review.headline()}, so --yes doesn't approve it; "
                    "run it without --yes to decide"
                )
                return False
            return True
    else:
        approve = ask_ticket
    print(f"checking {item.ticket_id} again with current prices")
    result = place_ticket(inbox, gate, item, "user:local", approve, lost)
    if result is None:
        print(f"error: ticket {item.ticket_id} is being placed elsewhere", file=sys.stderr)
        return 1
    if result.outcome == "submitted":
        status = result.order.status.value if result.order else "sent"
        print(f"placed: order {result.order.order_id if result.order else ''} is {status}")
        return 0
    if lost or refused:
        print(f"not placed: {(lost or refused)[0]}")
        return 1
    if result.outcome == "blocked":
        print(f"still in the inbox: {result.message}")
        return 1
    print("still in the inbox (not placed)")
    return 1


def place_ticket(
    inbox: Inbox,
    gate: OrderGate,
    item: InboxItem,
    by: str,
    approve: Callable[[Ticket], bool],
    lost: list[str],
) -> ProposalResult | None:
    """Claim the ticket, re-check it and place it if `approve` says yes. None when someone
    else has it. The claim is checked once more after the yes, since a prompt can sit open
    while the ticket expires or a tap places it."""
    claim = inbox.claim(item.ticket_id, by)
    if claim is None:
        return None

    def guarded(ticket: Ticket) -> bool:
        if not approve(ticket):
            return False
        if not inbox.holds(item.ticket_id, claim):
            lost.append("the ticket expired or was handled elsewhere while waiting")
            return False
        return True

    gate.approver = guarded
    gate.approved_by = by
    try:
        # the verdict the ticket showed, used again while it's fresh: the user saw that one
        result = gate.propose(item.intent, reviewed=item.review)
    except BaseException:
        inbox.release(item.ticket_id)
        raise
    if result.outcome == "submitted":
        inbox.resolve(item.ticket_id, "approved", by, f"placed as {result.ticket_id}")
    elif not lost:
        inbox.release(item.ticket_id)
    return result


def tap_placer(args: argparse.Namespace, journal: Journal, inbox: Inbox) -> PlaceTicket:
    """What an Approve tap does: the same re-check as `inbox approve`, approved by the tap
    unless the price moved too far from the one the user saw. A live ticket is placed only
    with `live_ok` (the web UI's Real money box), never from a Telegram tap."""

    def place(item: InboxItem, by: str, live_ok: bool = False) -> str:
        try:
            gate = _inbox_gate(args, journal, item)
        except SetupError as exc:
            return f"Not placed: {exc}."
        moved: list[str] = []

        def approve(ticket: Ticket) -> bool:
            if ticket.mode == "live" and not live_ok:
                # a phone tap is too easy for real money; the web UI asks for a ticked box
                moved.append(
                    "it's a live order (real money); approve it in the web UI with Real money "
                    "ticked, or with `opentrader inbox approve`"
                )
                return False
            review = ticket.review
            seen = item.review.at if item.review is not None else None
            if review is not None and review.needs_human and review.at != seen:
                # asked again (the ticket's verdict was stale), and the user hasn't seen this one
                why = f"the reviewer was asked again and now {review.headline()}"
                if review.reasons:
                    why += ": " + "; ".join(r.rstrip(".") for r in review.reasons)
                moved.append(f"{why}. Look at it again with `opentrader inbox approve`")
                return False
            # market prices, not order prices: a limit ticket's limit never moves
            drift = drifted(item.ref_price or item.est_price, ticket.ref_price or ticket.est_price)
            if drift:
                moved.append(drift)
            return drift is None

        try:
            # its own list: a ticket refused here is released for the next try, while one
            # that expired or was taken elsewhere is not
            lost: list[str] = []
            result = place_ticket(inbox, gate, item, by, approve, lost)
        except Exception as exc:  # the broker refused or is down: the ticket stays
            return f"Not placed, the broker said {type(exc).__name__}: {exc}. Still in the inbox."
        if result is None:
            return "Nothing done: it is being placed or declined elsewhere."
        news = ""
        review = result.review
        seen = item.review.at if item.review is not None else None
        if review is not None and review.verdict != "ok" and review.at != seen:
            news = f" {review.describe()}"  # asked again (the ticket's verdict was stale)
        if result.outcome == "submitted" and result.order is not None:
            order = result.order
            return f"Placed: order {order.order_id} is {order.status.value}.{news}"
        if lost:
            return f"Not placed: {lost[0]}."
        if moved:
            return f"Not placed: {moved[0]}. Still in the inbox."
        return f"Not placed, {result.message}. Still in the inbox."

    return place


def add_signal(args: argparse.Namespace, journal_path: str | None) -> int:
    journal = _need_journal(journal_path)
    if journal is None:
        return 2
    try:
        values = [_positive(v, n) for v, n in ((args.entry, "--entry"), (args.stop, "--stop"))]
        targets = tuple(_above_zero(t, "--target") for t in args.target or ())
        symbol = signal_instrument(args.symbol).symbol
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    signal = manual_signal(
        f"m-{uuid.uuid4().hex[:10]}",
        symbol,
        Side(args.side),
        datetime.now(UTC),
        entry=values[0],
        stop=values[1],
        targets=targets,
        note=args.note or "",
    )
    SignalQueue(journal).submit(signal)
    print(f"signal {signal.signal_id} queued: {args.side} {signal.instrument.symbol}")
    print("`opentrader run` hands it to the agent; any order it proposes waits in the inbox")
    return 0


def _positive(value: str | None, name: str) -> Decimal | None:
    return None if value is None else _above_zero(value, name)


def _above_zero(value: str, name: str) -> Decimal:
    try:
        number = Decimal(value)
    except InvalidOperation:
        raise ValueError(f"{name} must be a number") from None
    if not number.is_finite() or number <= 0:
        raise ValueError(f"{name} must be above zero")
    return number


def _path(value: str | None) -> str | None:
    return str(Path(value).expanduser()) if value else None


def progress(kind: str, data: Any) -> None:
    """Unattended runs show each tool the agent calls, so a slow model still shows signs of
    life; the journal keeps the rest."""
    if kind == "tool_start":
        print(f"          · {data.name}({json.dumps(data.arguments)})", flush=True)
    elif kind == "tool_end" and isinstance(data, ToolRun) and not data.ok:
        print(f"          · {data.call.name} failed: {data.result}", flush=True)
    elif kind == "consult" and isinstance(data, Consult):
        said = f"couldn't answer: {data.error}" if data.error else "answered"
        print(f"          · the {data.role} {said} ({data.seconds:.1f}s)", flush=True)


def loop_zone() -> tzinfo | None:
    """The zone of the signal loop's time stamps: New York in a loop the UI started, as its
    Activity page says (TZ does that too, but Windows ignores it), else this computer's."""
    from .surfaces.runner import PARENT_ENV

    return MARKET_TZ if os.environ.get(PARENT_ENV) else None


def _stamp() -> str:
    return datetime.now(loop_zone()).strftime("%H:%M:%S")


def run_lock(journal_path: str) -> Any:
    """Hold the lock that lets one signal loop work a journal at a time, so two loops don't
    hand the same signal to the agent twice. Returns the open lock file, to keep open while
    the loop runs, or None when another loop holds it. Released when the process ends."""
    if journal_path in ("", ":memory:"):
        return True  # a journal no other process can see
    path = Path(f"{journal_path}.run.lock")
    try:
        f = open(path, "a+", encoding="utf-8")  # noqa: SIM115 (held for the life of the loop)
    except OSError:
        return True  # nowhere to put a lock: carry on without one
    try:
        import fcntl

        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except ImportError:  # Windows
        try:
            import msvcrt

            f.seek(0)  # every loop locks the same first byte, wherever "a+" left it
            # typeshed declares these only when checking for Windows
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]
        except ImportError:
            return f
        except OSError:
            f.close()
            return None
    except OSError:
        f.close()
        return None
    f.seek(0)
    f.truncate()
    f.write(f"{os.getpid()}\n")
    f.flush()
    return f


def exit_on_sigterm() -> Callable[[], None]:
    """Make SIGTERM (`kill`, or the UI ending: see watch_parent) raise SystemExit, so the
    loop's `finally` cleanup runs instead of the process just vanishing. Returns a function
    that puts the previous handler back. Only the main thread can set one; elsewhere it's a
    no-op."""
    import signal

    if threading.current_thread() is not threading.main_thread():
        return lambda: None

    def terminated(signum: int, frame: Any) -> None:
        raise SystemExit(128 + signum)

    previous = signal.signal(signal.SIGTERM, terminated)

    def restore() -> None:
        signal.signal(signal.SIGTERM, previous)

    return restore


def run_automation(args: argparse.Namespace, journal_path: str | None) -> int:
    restore = exit_on_sigterm()
    try:
        return _run_automation(args, journal_path)
    finally:
        restore()


def _run_automation(args: argparse.Namespace, journal_path: str | None) -> int:
    from .surfaces.runner import watch_parent

    watch_parent()  # started by `opentrader ui`: stop when it does, even if it was killed
    if args.webhook is not None and args.once:
        print(
            "error: --webhook listens while `opentrader run` keeps going; drop --once",
            file=sys.stderr,
        )
        return 2
    if args.webhook is not None and journal_path in (None, "", ":memory:"):
        print(
            "error: --webhook needs the journal in a file, where `opentrader alerts add` "
            "keeps the alerts; set --journal or OPENTRADER_JOURNAL to a file",
            file=sys.stderr,
        )
        return 2
    journal = _need_journal(journal_path)
    if journal is None:
        return 2
    lock = run_lock(journal_path or "")
    if lock is None:
        print(
            "error: another `opentrader run` (or `opentrader ui`) is already handling signals "
            "for this journal; stop it first, or start `opentrader ui --no-signals`",
            file=sys.stderr,
        )
        return 2
    path = Path(args.config).expanduser()
    config = _load_automation(path)
    if config is None:
        return 2
    inbox = Inbox(journal, ttl=config.inbox_ttl)

    def make_agent(playbook: str | None, model: str | None, origin: str, budget: int) -> Agent:
        # [signals] desk: a desk handles each signal; its lead's tickets still only queue
        team = config.signal_desk if origin.startswith("signal:") else None
        desk = build_desk(
            model=args.model or model,
            playbook_name=playbook,
            data_ref=args.data,
            data_dir=args.data_dir,
            paper_state=_path(args.paper_state),
            risk_config=_path(args.risk),
            journal=journal,
            keeps_journal=True,
            broker_ref=args.broker,
            token_budget=budget,
            queue=inbox.add,
            source=origin,
            on_event=progress,
            reviewer_model=args.reviewer,
            desk_name=team,
        )
        if desk.gate is None:
            raise SetupError("no broker or market data; orders can't be proposed")
        stamp = _stamp()
        with_desk = f" with the {team} desk" if team else ""
        print(f"{stamp}  {origin}: asking {desk.model}{with_desk}", flush=True)
        return Agent(desk.engine, desk.session)

    feeds = open_feeds(config)
    if feeds is None:
        return 2

    def call_arrived(signal: Any) -> None:
        stamp = _stamp()
        side = signal.side.value if signal.side else "idea"
        who = f" from {signal.author}" if signal.author else ""
        what = describe_contract(signal.instrument)
        refused = refused_kind(signal.instrument, kinds) if kinds is not None else None
        why = f" ({refused})" if refused else ""
        print(f"{stamp}  {signal.source}: {side} {what}{who} queued{why}", flush=True)

    try:  # one-off closures in risk.toml count for "market" days too
        limits = RiskLimits.load(Path(args.risk) if args.risk else None)
        closed, kinds = limits.market_closed_dates, limits.asset_classes
    except (ValueError, OSError):
        # the risk checks report a bad file on the first proposal
        closed, kinds = frozenset(), None
    calendar = MarketCalendar(closed)
    automation = Automation(
        journal,
        config,
        make_agent,
        calendar=calendar,
        feeds=feeds,
        on_signal=call_arrived,
        asset_classes=kinds,
    )
    destinations = open_destinations(config, feeds)
    if destinations is None:
        return 2
    approvals = None
    telegram = next((d for d in destinations if d[0].takes_taps), None)
    if telegram is not None:
        approvals = Approvals(
            journal,
            inbox,
            telegram[1],
            ref=telegram[0].ref,
            chat=telegram[0].chat,
            place=tap_placer(args, journal, inbox),
            buttons=telegram[0].approvals,
            clock=lambda: datetime.now(UTC),
        )
    outbox = None
    if destinations:
        outbox = Outbox(
            journal,
            inbox,
            destinations,
            clock=lambda: datetime.now(UTC),
            halt_path=halt_path(),
            ui_url=ui_inbox_url(),
        )
    sync = order_sync(args, journal, config)
    server = None
    if args.webhook is not None:
        server = start_webhook(journal_path or "", args.webhook)
        if server is None:
            return 2
    jobs = ", ".join(j.name for j in config.jobs) or "none"
    for source, _feed in feeds:
        print(f"reading {len(source.chats)} chat(s) from {source.ref}")
    if approvals is not None:
        how = "with Approve and Decline buttons" if approvals.buttons else "to read"
        print(f"sending tickets to {approvals.ref} {how}")
    for n, _notifier in destinations:
        alerts = ", ".join(k for k in ALERT_KINDS if k in n.alerts) or "no alerts"
        brief = ""
        if n.brief is not None:
            brief = f"; morning brief at {n.brief.at:%H:%M} New York, {n.brief.days} days"
        print(f"alerts to {n.ref} ({n.where()}): {alerts}{brief}")
    print(f"opentrader run · signals and jobs ({jobs}) · tickets go to the inbox · Ctrl-C stops")
    waiting = len(automation.signals.unhandled())
    if waiting:
        print(f"{waiting} new signal{'s' if waiting > 1 else ''} to look at", flush=True)
    try:
        while True:
            if outbox is not None:  # before the agent runs, which can be slow
                notify_pass(args, journal, inbox, config, approvals, calendar, outbox, sync)
            outcomes = automation.run_once()
            for outcome in outcomes:
                stamp = _stamp()
                if outcome.error:
                    print(f"{stamp}  {outcome.origin}: failed, {outcome.error}")
                elif outcome.tickets:
                    tickets = ", ".join(outcome.tickets)
                    print(f"{stamp}  {outcome.origin}: {tickets} waiting in `opentrader inbox`")
                elif outcome.answer.strip():
                    print(f"{stamp}  {outcome.origin}: no order. {outcome.answer.strip()[:300]}")
                else:
                    print(
                        f"{stamp}  {outcome.origin}: no order, and the model gave no reason "
                        "(`opentrader journal --all` shows what it did)"
                    )
            if outbox is not None:
                outbox.saw(outcomes)
                notify_pass(args, journal, inbox, config, approvals, calendar, outbox, sync)
            else:  # no alerts to send, but a crypto buy's stop-loss may wait on its fill
                check_fills(sync)
            if args.once:
                return 0
            clock.sleep(max(args.every, 1))
    except KeyboardInterrupt:
        print("\nstopped; a signal cut off midway is looked at again on the next run")
        return 0
    except Exception as exc:
        # the loop itself broke: say so where the user will see it, then stop as before
        if outbox is not None:
            for line in outbox.loop_failed(f"{type(exc).__name__}: {exc}"):
                print(line, flush=True)
        raise
    finally:
        if server is not None:
            server.stop()
        if hasattr(lock, "close"):
            lock.close()  # the next loop may start now, even in this process


UI_PORT_ENV = "OPENTRADER_UI_PORT"  # set by `opentrader ui` for the loop it starts
UI_URL_ENV = "OPENTRADER_UI_URL"  # and, on your own server, its public address
SYNC_EVERY = 60.0  # seconds between order syncs, for fill alerts


def ui_inbox_url() -> str | None:
    """The web UI's inbox, when the UI started this loop and so its port is known. Never
    the login key: the link opens the inbox in a browser that is already signed in."""
    url = os.environ.get(UI_URL_ENV, "")
    if url.startswith("https://"):
        return url.rstrip("/") + "/inbox"
    port = os.environ.get(UI_PORT_ENV, "")
    return f"http://127.0.0.1:{port}/inbox" if port.isdigit() and port != "0" else None


def order_sync(
    args: argparse.Namespace, journal: Journal, config: AutomationConfig
) -> Callable[[], None]:
    """A call that asks the broker what filled since the last call, at most once a minute:
    when a destination wants fills, exits or expiries (stops and targets fill, and options
    expire, while nobody is watching), and while a crypto buy's stop-loss waits for its buy
    to fill (the gate places it only once a sync sees the fill). Otherwise it does nothing."""
    alerts = any(n.alerts & {"fills", "exits", "expiries"} for n in config.notifiers)
    gate: list[OrderGate] = []
    last = [0.0]

    def sync() -> None:
        if clock.monotonic() - last[0] < SYNC_EVERY and last[0]:
            return
        if not alerts and not stops_waiting(journal):
            return
        last[0] = clock.monotonic()
        if not gate:
            data, broker = open_connectors(
                args.data, args.data_dir, _path(args.paper_state), args.broker
            )
            if not (broker and data):
                return  # tried again in SYNC_EVERY: a keychain locked at boot, a blip
            gate.append(OrderGate(broker, data, journal))
        gate[0].sync()

    return sync


def notify_pass(
    args: argparse.Namespace,
    journal: Journal,
    inbox: Inbox,
    config: AutomationConfig,
    approvals: Approvals | None,
    calendar: MarketCalendar,
    outbox: Outbox | None = None,
    sync: Callable[[], None] | None = None,
) -> None:
    """Act on taps and send Telegram's tickets, send the other alerts, and the morning
    brief where it is due. Nothing here may stop the run: each failure is a line."""
    stamp = _stamp()
    if approvals is not None:
        try:
            for line in approvals.run_once():
                print(f"{stamp}  {line}", flush=True)
        except Exception as exc:  # the chat app being down must not stop the run
            error = safe_error(f"{type(exc).__name__}: {exc}")
            print(f"{stamp}  {approvals.ref}: failed, {error}", flush=True)
    if outbox is None and approvals is not None and config.notify is not None:
        # called with Telegram only (an older caller): its brief, as before
        outbox = Outbox(journal, inbox, [(config.notify, approvals.notifier)], clock=journal.clock)
    if outbox is None:
        return
    check_fills(sync)
    try:
        lines = outbox.run_once()
        lines += outbox.briefs(calendar, lambda: build_brief(args, journal, inbox))
    except Exception as exc:  # a bug here must not stop the run either
        lines = [f"alerts: failed, {safe_error(f'{type(exc).__name__}: {exc}')}"]
    for line in lines:
        print(f"{stamp}  {line}", flush=True)


def check_fills(sync: Callable[[], None] | None) -> None:
    if sync is None:
        return
    try:
        sync()
    except Exception as exc:  # the broker being down must not stop the run
        error = safe_error(f"{type(exc).__name__}: {exc}")
        print(f"{_stamp()}  couldn't check for fills: {error}", flush=True)


def list_jobs(config_path: str, journal_path: str | None) -> int:
    path = Path(config_path).expanduser()
    config = _load_automation(path)
    if config is None:
        return 2
    if not path.exists():
        print(f"no automation file at {path}; see docs/signals.md for an example")
        return 0
    s = config
    print(f"automation from {path}")
    print(f"  signals go to the {s.signal_playbook or 'default'} playbook")
    if s.signal_desk:
        print(f"  signals are handled by the {s.signal_desk} desk; its tickets wait in the inbox")
    print(f"  unapproved tickets expire after {int(s.inbox_ttl.total_seconds() // 60)} minutes")
    for source in config.sources:
        who = f", only {', '.join(sorted(source.authors))}" if source.authors else ""
        print(f"  reads {', '.join(sorted(source.chats))} from {source.ref}{who}")
    for n in config.notifiers:
        if n.takes_taps:
            how = "with Approve and Decline buttons" if n.approvals else "without buttons"
            print(f"  sends tickets to chat {n.chat} on {n.ref} {how}")
        others = n.alerts - {"tickets"} if n.takes_taps else n.alerts
        if others:
            print(f"  sends {', '.join(k for k in ALERT_KINDS if k in others)} to {n.ref}")
        if n.brief is not None:
            print(f"  morning brief to {n.ref}: {n.brief.at:%H:%M} New York, {n.brief.days} days")
    if not config.jobs:
        print("  no jobs")
        return 0
    journal = Journal(journal_path) if journal_path and Path(journal_path).exists() else None
    automation = Automation(journal, config, None) if journal else None  # type: ignore[arg-type]
    for job in config.jobs:
        last = automation.last_run(job) if automation else None
        ran = f", last ran {last.astimezone():%Y-%m-%d %H:%M}" if last else ""
        playbook = f", {job.playbook} playbook" if job.playbook else ""
        print(f"  {job.name}: {job.at:%H:%M} New York, {job.days} days{playbook}{ran}")
    return 0


def list_alerts(journal_path: str | None) -> int:
    journal = _need_journal(journal_path)
    if journal is None:
        return 2
    alerts = Alerts(journal).active()
    if not alerts:
        print("no TradingView alerts; add one with `opentrader alerts add <name>`")
        return 0
    for a in alerts:
        symbols = ", ".join(sorted(a.symbols)) or "any symbol"
        note = f" ({a.note})" if a.note else ""
        print(f"  {a.name}: {symbols}, added {a.created_at.astimezone():%Y-%m-%d}{note}")
    return 0


def add_alert(args: argparse.Namespace, journal_path: str | None) -> int:
    journal = _need_journal(journal_path)
    if journal is None:
        return 2
    symbols = frozenset(
        s.strip().upper() for group in args.symbol or () for s in group.split(",") if s.strip()
    )
    try:
        secret = Alerts(journal).add(args.name, symbols, args.note or "")
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"alert {args.name} added. Its secret is shown only now; keep it out of chats.\n")
    print("Paste this as the alert's message in TradingView (fill in stop and target, or")
    print("leave them empty):\n")
    print("  " + message_template(args.name, secret, args.side))
    print(f"\nand set the alert's webhook URL to your tunnel's address plus {WEBHOOK_PATH}.")
    print("Then run `opentrader run --webhook 8765`; see docs/signals.md for the tunnel.")
    symbol = min(symbols) if symbols else "SPY"
    test = json.dumps(
        {
            "alert": args.name,
            "secret": secret,
            "ticker": symbol,
            "action": args.side,
            "time": "test-1",
            "message": "a test alert from curl",
        }
    )
    print("\nTo test it without TradingView, while the run is going (change time for each try):\n")
    print(f"  curl -X POST http://127.0.0.1:8765{WEBHOOK_PATH} -d '{test}'")
    return 0


def revoke_alert(journal_path: str | None, name: str) -> int:
    journal = _need_journal(journal_path)
    if journal is None:
        return 2
    if not Alerts(journal).revoke(name):
        print(f"error: no alert {name}", file=sys.stderr)
        return 1
    print(f"revoked {name}; its secret no longer works")
    return 0


def _listen_address(value: str) -> tuple[str, int]:
    host, _, port = value.rpartition(":")
    if ":" in host or "[" in host or "]" in host:
        raise argparse.ArgumentTypeError(
            "only IPv4 hosts such as 127.0.0.1 or 0.0.0.0 work, not IPv6"
        )
    try:
        number = int(port)
    except ValueError:
        raise argparse.ArgumentTypeError("use PORT or HOST:PORT, such as 8765") from None
    if not 0 <= number < 65536:
        raise argparse.ArgumentTypeError(
            "the port must be between 0 and 65535 (0 picks any free port)"
        )
    return host or "127.0.0.1", number


def start_webhook(journal_path: str, address: tuple[str, int]) -> WebhookServer | None:
    def arrived(signal: Any, fresh: bool) -> None:
        stamp = _stamp()
        what = f"{signal.side.value if signal.side else 'idea'} {signal.instrument.symbol}"
        status = "queued" if fresh else "a repeat, ignored"
        print(f"{stamp}  {signal.source}: {what} {status}", flush=True)

    def refused(reason: str) -> None:
        stamp = _stamp()
        print(f"{stamp}  webhook refused an alert: {reason}", flush=True)

    try:
        server = WebhookServer(journal_path, *address, on_signal=arrived, on_refused=refused)
    except OSError as exc:
        print(f"error: can't listen on {address[0]}:{address[1]}: {exc}", file=sys.stderr)
        # Windows says 10048 for a port in use, or 10013 when its owner holds it exclusively
        if exc.errno == errno.EADDRINUSE or getattr(exc, "winerror", None) in (10013, 10048):
            port = address[1]
            which = f"`netstat -ano | findstr :{port}`" if os.name == "nt" else f"`lsof -i :{port}`"
            print(
                f"another program has that port, often an earlier `opentrader run`; "
                f"{which} shows which, or pick another port",
                file=sys.stderr,
            )
        return None
    server.start()
    host, port = server.address
    print(f"listening for TradingView alerts on http://{host}:{port}{WEBHOOK_PATH}")
    if host not in ("127.0.0.1", "localhost", "::1"):
        print("warning: listening beyond this computer; only alerts with a valid secret count")
    return server


def open_feeds(config: AutomationConfig) -> list[tuple[Any, Any]] | None:
    connectors = connector_registry()
    notify = config.notify
    feeds = []
    for source in config.sources:
        # a bot that both reads a group and sends tickets is opened once: its updates carry both
        extra = {"notify_chat": notify.chat} if notify and notify.ref == source.ref else {}
        try:
            feed = _open(connectors, source.ref, {}, chats=sorted(source.chats), **extra)
        except Exception as exc:
            print(f"error: can't open {source.ref}: {exc}", file=sys.stderr)
            return None
        feeds.append((source, feed))
    return feeds


def open_destination(n: Notify, feeds: Sequence[tuple[Any, Any]] = ()) -> Notifier:
    """The notifier for one [[notify]] destination. Telegram's bot is the source's own feed
    when it also reads a group: one getUpdates stream carries both messages and taps."""
    notifier = None
    if n.connector == "telegram":
        notifier = next((feed for source, feed in feeds if source.ref == n.ref), None)
    if notifier is None:
        notifier = _open(connector_registry(), n.ref, {}, chats=[], **n.context())
    if not isinstance(notifier, Notifier):
        raise ConnectorError(f"{n.ref} can't send messages; [[notify]] needs a connector that can")
    return notifier


def open_destinations(
    config: AutomationConfig, feeds: Sequence[tuple[Any, Any]] = ()
) -> list[tuple[Notify, Notifier]] | None:
    """Every [[notify]] destination, opened. None (and an error) when one can't be: better
    to stop at the start than to find out from a silent phone."""
    out = []
    for n in config.notifiers:
        try:
            out.append((n, open_destination(n, feeds)))
        except Exception as exc:
            error = safe_error(str(exc))
            print(f"error: can't open {n.ref} for [[notify]]: {error}", file=sys.stderr)
            return None
    return out


def build_brief(args: argparse.Namespace, journal: Journal, inbox: Inbox) -> Any:
    """Today's brief from the broker and the journal."""
    data, broker = open_connectors(args.data, args.data_dir, _path(args.paper_state), args.broker)
    account, positions, quotes = None, [], {}
    if broker is not None:
        try:
            account, positions = broker.account(), broker.positions()
        except Exception as exc:
            print(f"warning: {args.broker}: {exc}", file=sys.stderr)
        for position in positions:
            try:
                if data is not None:
                    quotes[position.instrument.symbol] = data.quote(position.instrument)
            except Exception:
                pass  # the brief shows the position without today's price
    return morning_brief(
        now=datetime.now(UTC),
        journal=journal,
        inbox=inbox,
        calendar=MarketCalendar(),
        account=account,
        positions=positions,
        quotes=quotes,
        halted=halt_path().exists(),
    )


def show_brief(args: argparse.Namespace, journal_path: str | None) -> int:
    journal = _need_journal(journal_path)
    if journal is None:
        return 2
    brief = build_brief(args, journal, Inbox(journal))
    print(brief.title)
    print(brief.body)
    if not args.send:
        return 0
    config = _load_automation(Path(args.config).expanduser())
    if config is None:
        return 2
    wanted = [n for n in config.notifiers if n.brief is not None]
    if not wanted:
        print(
            "error: --send needs a [[notify]] destination with a brief time in the automation file",
            file=sys.stderr,
        )
        return 2
    status = 0
    for n in wanted:
        try:
            notifier = open_destination(n)
        except Exception as exc:
            print(f"error: can't open {n.ref}: {safe_error(str(exc))}", file=sys.stderr)
            status = 1
            continue
        error = send_safely(notifier, brief)
        payload = {"ref": n.ref, "dest": destination_id(n), "error": error}
        journal.record("brief_failed" if error else "brief_sent", payload)
        if error:
            print(f"error: couldn't send it to {n.ref}: {error}", file=sys.stderr)
            status = 1
        else:
            print(f"sent to {n.ref}")
    return status


def notify_test_message(n: Notify) -> Any:
    from .core.ports import Notification

    brief = f" and the morning brief at {n.brief.at:%H:%M} New York time" if n.brief else ""
    return Notification(
        "Test from opentrader",
        f"If you can read this, {n.ref} works. It gets {describe_alerts(n.alerts)}{brief}. "
        "Nothing to do.",
        link=ui_inbox_url(),
    )


def send_tests(
    config: AutomationConfig, journal: Journal, ref: str | None = None
) -> list[tuple[str, str | None]]:
    """A test message to each destination, or to the one `ref` names: (ref, error or
    None). Journaled like any alert, as kind "test"."""
    results = []
    for n in config.notifiers:
        if ref is not None and n.ref != ref:
            continue
        try:
            notifier = open_destination(n)
        except Exception as exc:
            error: str | None = safe_error(f"can't open it: {exc}")
        else:
            error = send_safely(notifier, notify_test_message(n))
        payload = {"kind": "test", "ref": n.ref, "key": f"test:{journal.clock():%Y%m%d%H%M%S}"}
        if error:
            journal.record("notify_failed", payload | {"error": error})
        else:
            journal.record("notify_sent", payload | {"title": "Test from opentrader"})
        results.append((n.ref, error))
    return results


def notify_command(args: argparse.Namespace, journal_path: str | None) -> int:
    path = Path(args.config).expanduser()
    config = _load_automation(path)
    if config is None:
        return 2
    if not config.notifiers:
        print(f"no [[notify]] destinations in {path}; see Notifications in docs/signals.md")
        return 0 if args.notify_command != "test" else 2
    if args.notify_command == "test":
        if args.ref and args.ref not in {n.ref for n in config.notifiers}:
            print(f"error: no [[notify]] destination {args.ref} in {path}", file=sys.stderr)
            return 2
        journal = _need_journal(journal_path)
        if journal is None:
            return 2
        status = 0
        for ref, error in send_tests(config, journal, args.ref):
            if error:
                print(f"  {ref}: couldn't send: {error}")
                status = 1
            else:
                print(f"  {ref}: sent a test message")
        return status
    print(f"notifications from {path}")
    for n in config.notifiers:
        print(f"  {n.ref}, to {n.where()}")
        print(f"    gets {describe_alerts(n.alerts)}")
        if n.connector == "telegram" and n.takes_taps:
            how = "with Approve and Decline buttons" if n.approvals else "without buttons"
            print(f"    tickets {how}")
        elif "tickets" in n.alerts:
            print("    tickets to read; approve them in the web UI or with `opentrader inbox`")
        if n.brief is not None:
            print(f"    morning brief at {n.brief.at:%H:%M} New York time, {n.brief.days} days")
    print("send each a test with: opentrader notify test [REF]")
    return 0


def list_chats(ref: str) -> int:
    """The chat ids a signal connector can read, to copy into automation.toml."""
    try:
        feed = _open(connector_registry(), ref, {}, chats=[])
        found = feed.chats()
    except Exception as exc:
        print(f"error: {ref}: {exc}", file=sys.stderr)
        return 1
    if not found:
        print(f"{ref} sees no chats yet")
        if ref.startswith("telegram:"):
            print("add the bot to a group (or send it a message), then try again")
        return 0
    print(f"chats {ref} can read (put the ids in a [[sources]] entry's chats):")
    for chat_id, title in found:
        print(f"  {chat_id:>16}  {title}")
    return 0


def show_parse(text: str, crypto: bool = False) -> int:
    """How a chat message would be read: the call found in it, or why it would be skipped."""
    call = parse_call(text, datetime.now(UTC), crypto=crypto)
    if call is None:
        print("no trade call found: needs one side (buy, sell, long, short, BTO, STO, STC) and")
        print("one stock, option contract with its expiry (AAPL 190C 11/20) or US dollar crypto")
        print("pair (BTC/USD); this message would be skipped")
        return 1
    inst = resolve_instrument(call.symbol)
    side = call.side.value if call.side else "no side (read as a buy to open)"
    named = f" ({describe_contract(inst)})" if inst.option is not None else ""
    print(f"{side} {call.symbol}{named}")
    for label, value in (("entry", call.entry), ("stop", call.stop)):
        if value is not None:
            print(f"  {label} {value}")
    if call.targets:
        print("  targets " + ", ".join(str(t) for t in call.targets))
    return 0


class UiConnectors:
    """The web UI's market data and broker, opened once and kept: pages ask on every load.
    A broker that failed to open is tried again at most every RETRY seconds. `use` holds
    them for one page at a time, since an adapter needn't take calls from two threads.
    `problem` says why something couldn't be opened; it is printed once, not on every try."""

    RETRY = 30.0

    def __init__(self, args: argparse.Namespace, quiet: bool = False) -> None:
        self.args = args
        self.quiet = quiet  # a second set for the same settings: the first one warns
        self.use = threading.Lock()
        self._open_lock = threading.Lock()
        self._pair: tuple[MarketDataPort | None, BrokerPort | None] | None = None
        self._tried = 0.0
        self.problem: str | None = None
        self._said: set[str] = set()

    def get(self) -> tuple[MarketDataPort | None, BrokerPort | None]:
        with self._open_lock:
            stale = self._pair is None or (
                self._pair[1] is None and clock.monotonic() - self._tried > self.RETRY
            )
            if stale:
                a = self.args
                problems: list[str] = []
                self._pair = open_connectors(
                    a.data, a.data_dir, _path(a.paper_state), a.broker, problems
                )
                self._tried = clock.monotonic()
                self.problem = "; ".join(problems) or None
                for text in problems:
                    if text not in self._said and not self.quiet:
                        print(f"warning: {text}", file=sys.stderr)
                    self._said.add(text)
            assert self._pair is not None
            return self._pair

    def reset(self) -> None:
        """Open them again on the next page: an account was connected or disconnected."""
        with self._open_lock:
            self._pair = None

    def mode(self) -> str | None:
        """paper or live, from the opened broker; None when it couldn't be opened. Only the
        first call opens anything: the sidebar asks on every page, the desk retries."""
        pair = self._pair or self.get()
        return getattr(pair[1], "mode", None) if pair[1] is not None else None


def ui_snapshot(
    args: argparse.Namespace, connectors: UiConnectors | None = None, journal: Journal | None = None
) -> Any:
    """The account, positions, quotes and open orders, read fresh for each page: `opentrader
    run` may be trading in another process. With `journal`, the paper broker's own changes
    (resting orders filled, options exercised or expired) are journaled first, so the desk
    shows them without a chat or the signal loop running."""
    from .builtin.paper import PaperBroker
    from .surfaces.web import Snapshot

    connectors = connectors or UiConnectors(args)
    data, broker = connectors.get()
    if broker is None:
        why = connectors.problem or f"{args.broker} could not be opened"
        return Snapshot(error=f"{why}. Restart `opentrader ui` once it's fixed.")
    with connectors.use:
        if journal is not None and data is not None and isinstance(broker, PaperBroker):
            try:
                OrderGate(broker, data, journal).sync()
            except Exception:
                pass  # the page still shows the account; the next sync journals it
        return _read_snapshot(data, broker)


def _read_snapshot(data: MarketDataPort | None, broker: BrokerPort) -> Any:
    from .surfaces.web import Snapshot

    try:
        account, positions = broker.account(), broker.positions()
        orders = [
            o for o in broker.orders() if o.status.value in ("pending", "open", "partially_filled")
        ]
    except Exception as exc:
        return Snapshot(error=f"{type(exc).__name__}: {exc}")
    quotes = {}
    for position in positions:
        try:
            if data is not None:
                quotes[position.instrument.symbol] = data.quote(position.instrument)
        except Exception:
            pass  # the page shows the position without today's price
    return Snapshot(account, positions, quotes, orders)


def build_ui(args: argparse.Namespace, journal_path: str, remote: Any = None) -> Any:
    """The web UI's pages and chat, without the server. `remote`: remote mode's sign-in
    (a RemoteAuth), or None for the loopback key link."""
    from .surfaces.chat import ChatStore, WebChat
    from .surfaces.runner import SignalRunner
    from .surfaces.trading import UiTrader
    from .surfaces.web import BacktestRequest, SymbolData, WebApp, read_symbol

    journal = Journal(journal_path, check_same_thread=False)
    inbox = Inbox(journal)
    risk = _path(args.risk)
    # Opened once, not per page. Charts get their own, so a slow price history doesn't hold
    # up the desk.
    desk_connectors, charts = UiConnectors(args), UiConnectors(args, quiet=True)

    def limits() -> dict[str, str]:
        return RiskLimits.load(Path(risk) if risk else None).describe()

    def start_chat(chat: WebChat) -> Desk:
        # its own connection: the chat runs in its own thread while pages read the journal
        return build_desk(
            model=chat.model or args.model,
            playbook_name=chat.playbook,
            desk_name=chat.desk_name,
            data_ref=args.data,
            data_dir=args.data_dir,
            paper_state=_path(args.paper_state),
            risk_config=risk,
            journal=Journal(journal_path, check_same_thread=False),
            keeps_journal=True,
            broker_ref=args.broker,
            token_budget=args.token_budget,
            source="web",
            on_event=chat.on_event,
            ask=chat.ask_ticket,
            approver=chat.ask_tool,
            on_auto_approve=chat.on_auto_approve,
            reviewer_model=args.reviewer,
        )

    def trade_gate() -> OrderGate:
        """A gate for the user's own clicks: the click is the approval, rules don't apply."""
        desk = build_desk(
            model=None,
            playbook_name=None,
            data_ref=args.data,
            data_dir=args.data_dir,
            paper_state=_path(args.paper_state),
            risk_config=risk,
            journal=journal,
            keeps_journal=True,
            broker_ref=args.broker,
            token_budget=0,
            source="web",
            ask=lambda ticket: True,
            reviewer_model=args.reviewer,
        )
        if desk.gate is None:
            raise SetupError(f"{args.broker} or its market data could not be opened")
        desk.gate.standing = None
        desk.gate.approved_by = "web:local"
        return desk.gate

    # The order ticket, Add/Change stop and option closes: previewed and placed through a
    # gate like Close's; option chains come from the charts' feed.
    trader = UiTrader(
        trade_gate,
        data=lambda: charts.get()[0],
        data_lock=charts.use,
        limits=lambda: RiskLimits.load(Path(risk) if risk else None),
    )

    def cancel(order_id: str) -> str:
        try:
            order = trade_gate().cancel(order_id)
        except Exception as exc:
            return f"Not cancelled: {type(exc).__name__}: {exc}"
        return f"Order {order.order_id} is {order.status.value}."

    def close(symbol: str, live_ok: bool = False) -> str:
        try:
            gate = trade_gate()
            if gate.broker.mode == "live" and not live_ok:
                return "Not closed: this is a live account; tick Real money to close it."
            position = next(
                (p for p in gate.broker.positions() if p.instrument.symbol == symbol), None
            )
            if position is None or not position.quantity:
                return f"You don't hold {symbol}."
            # the position's own exits (its stop and target) would sell the same shares again;
            # orders to buy more are a separate decision and stay
            exit_side = Side.SELL if position.quantity > 0 else Side.BUY
            exits = [
                order.order_id
                for order in gate.broker.orders()
                if order.status.value in ("pending", "open", "partially_filled")
                and order.intent.instrument.symbol == symbol
                and order.intent.side == exit_side
            ]
            cancelled: list[str] = []
            refused: list[str] = []

            def approve(ticket: Ticket) -> bool:
                # only once the close passed every check, so a blocked close keeps its stop
                for order_id in exits:
                    old = gate.cancel(order_id)
                    if old.status is not OrderStatus.CANCELED:
                        refused.append(f"its exit order {order_id} is {old.status.value} now")
                        return False
                    cancelled.append(old.order_id)
                return True

            gate.approver = approve
            intent = OrderIntent(
                position.account_ref,
                position.instrument,
                exit_side,
                abs(position.quantity),
                rationale="closed from the web UI",
                source="user",
            )
            result = gate.propose(intent, replacing=exits)
        except Exception as exc:
            bare = " Its exit orders were cancelled, so it has no stop now." if cancelled else ""
            return f"Not closed: {type(exc).__name__}: {exc}.{bare}"
        note = (
            f" Cancelled its {len(cancelled)} exit order{'s' * (len(cancelled) != 1)} first."
            if cancelled
            else ""
        )
        if result.outcome == "submitted" and result.order is not None:
            order = result.order
            return f"Closing {symbol}: order {order.order_id} is {order.status.value}.{note}"
        bare = " Its exit orders were cancelled, so it has no stop now." if cancelled else ""
        return f"Not closed: {refused[0] if refused else result.message}.{bare}"

    def symbol_data(symbol: str, span: str = "6M") -> SymbolData:
        data, _ = charts.get()
        if data is None:
            return SymbolData(error=f"No market data: {charts.problem or 'no data connector'}.")
        with charts.use:
            return read_symbol(data, symbol, span)

    # the symbol page's price poll: a quote each time, the previous close once an hour and
    # again when the quote is from a new day (the open: yesterday's close is the previous one)
    closes: dict[str, tuple[float, date, Any]] = {}

    def live_quote(symbol: str) -> SymbolData:
        data, _ = charts.get()
        if data is None:
            return SymbolData(error="no market data")
        instrument = resolve_instrument(symbol)
        with charts.use:
            try:
                quote = data.quote(instrument)
            except Exception:
                return SymbolData(error="no quote")
            ts = quote.ts if quote.ts.tzinfo else quote.ts.replace(tzinfo=UTC)
            day = ts.astimezone(MARKET_TZ).date()
            seen = closes.get(symbol)
            if seen is None or seen[1] != day or clock.monotonic() - seen[0] > 3600:
                prev = read_symbol(data, symbol, "1M").prev_close
                closes[symbol] = seen = (clock.monotonic(), day, prev)
        return SymbolData(quote, (), prev_close=seen[2])

    store = ChatStore(home() / "chats")
    models = [m for m in (args.model, os.environ.get("OPENTRADER_MODEL"), DEFAULT_MODEL) if m]
    models += [summary.model for summary in store.list() if summary.model]
    lib = load_library(home())
    teams = load_desks(home())

    def chat_model(model: str | None, playbook: str | None, desk: str | None = None) -> str:
        """The model a chat's next reply goes to, as `build_desk` picks it."""
        team = teams.desks.get(desk) if desk else None
        book = lib.playbooks.get(playbook or (team.playbook if team else None) or "")
        return (
            model
            or args.model
            or (team.model if team is not None else None)
            or (book.model if book is not None else None)
            or os.environ.get("OPENTRADER_MODEL")
            or DEFAULT_MODEL
        )

    runner = None
    if not args.no_signals:
        # `opentrader run` with the same settings, as a child process
        command = [sys.executable, "-m", "opentrader", "run", "--journal", journal_path]
        for flag, value in (
            ("--broker", args.broker),
            ("--data", args.data),
            ("--data-dir", args.data_dir),
            ("--paper-state", args.paper_state),
            ("--risk", args.risk),
            ("--config", args.config),
            ("--model", args.model),
            ("--reviewer", args.reviewer),
        ):
            if value is not None:
                command += [flag, str(value)]
        command += ["--every", str(args.every)]
        runner = SignalRunner(command)
    backtests = BacktestStore(home() / "backtests")

    def backtest(req: BacktestRequest) -> str:
        try:
            result = run_backtest(
                open_data(args.data, args.data_dir, args.broker),
                req.strategy,
                req.symbols,
                start=req.start,
                end=req.end,
                limits=backtest_limits(risk, req.playbook),
                equity=req.equity,
                params=parse_params([req.settings]) if req.settings.strip() else {},
                playbook=req.playbook,
                signals=req.signals,
            )
        except SetupError as exc:
            raise BacktestError(str(exc)) from None
        return backtests.save(result)

    automation_file = Path(args.config).expanduser()

    def run_doctor(skip_model: bool, model: str | None) -> list[tuple[str, str]]:
        check = Checkup(echo=None)
        doctor(
            model or args.model,
            args.data,
            args.data_dir,
            args.broker,
            risk,
            journal_path,
            skip_model=skip_model,
            paper_state=_path(args.paper_state),
            check=check,
            reviewer_model=args.reviewer,
            automation=str(automation_file),
            server=UiServer.from_args(args),
        )
        return check.lines

    def notify_test(ref: str | None) -> list[tuple[str, str | None]]:
        """The Notifications page's Send test: the file as it is now, opened afresh."""
        config = AutomationConfig.load(automation_file)
        # its own connection: pages run on their own threads
        return send_tests(config, Journal(journal_path), ref)

    def keys() -> list[tuple[str, str, str]]:
        refs = [args.broker, args.data]
        try:
            config = AutomationConfig.load(automation_file)
            refs += [source.ref for source in config.sources]
            refs += [n.ref for n in config.notifiers]
        except (ValueError, OSError):
            pass  # the Automation settings page says what's wrong with the file
        return key_status([r for r in refs if r])

    web_chat = WebChat(
        start_chat,
        lambda ticket: textwrap.dedent(format_ticket(ticket)),
        store=store,
        model=args.model,
        playbook=args.playbook,
        desk=args.desk,
        resolve_model=chat_model,
    )

    def risk_saved(limits: RiskLimits) -> None:
        """A change to risk.toml applies to the open chat's next order too. Everything else
        (Approve, Close, the signal loop) reads the file for each order."""
        desk = web_chat.desk
        if desk is not None and desk.gate is not None:
            book = desk.playbook
            desk.gate.set_limits(limits.tightened(book.risk) if book is not None else limits)

    # the MCP page: the chats' own bridge (connected in the background), sign-in as
    # `opentrader mcp login` does it, opening the browser on this machine
    import webbrowser

    from .surfaces.mcp_ui import McpPanel

    mcp_file = mcp_path()
    mcp_panel = McpPanel(
        mcp_file,
        bridge=lambda: shared_bridge(mcp_file, home() / "logs", start=False),
        store=KeychainOAuthStore(),
        open_browser=webbrowser.open,
        log_dir=home() / "logs",
        keychain=require_keychain,
    )

    from .surfaces.connectors_ui import ConnectorsPanel

    def connected(ref: str) -> None:
        desk_connectors.reset()
        charts.reset()

    connectors_panel = ConnectorsPanel(
        lambda: [args.broker, args.data],
        connector_registry,
        live_enabled=lambda ref: live_enabled(ref, journal_path),
        on_connected=connected,
    )

    return WebApp(
        journal,
        snapshot=lambda: ui_snapshot(args, desk_connectors, journal),
        broker_mode=desk_connectors.mode,
        place=tap_placer(args, journal, inbox),
        halt_path=halt_path(),
        limits=limits,
        describe=summarize,
        chat=web_chat,
        symbol_data=symbol_data,
        live_quote=live_quote,
        cancel=cancel,
        close=close,
        models=list(dict.fromkeys(models)),
        playbooks=sorted(lib.playbooks),
        desks=sorted(teams.desks),
        runner=runner,
        backtest=backtest,
        backtests=backtests,
        automation_path=str(automation_file),
        risk_path=Path(risk) if risk else None,
        usage_path=usage_path(),
        on_risk_saved=risk_saved,
        doctor=run_doctor,
        notify_test=notify_test,
        keys=keys,
        trading=trader,
        mcp=mcp_panel,
        connectors=connectors_panel,
        remote=remote,
    )


def ui_remote(args: argparse.Namespace) -> tuple[Any, Any, list[str]]:
    """Remote mode's sign-in and TLS for `opentrader ui`, from its flags: (RemoteAuth or
    None on 127.0.0.1, an SSLContext or None, and every reason it may not start)."""
    import ssl

    from .surfaces.remote import RemoteAuth
    from .surfaces.web import tls_context

    plan, problems = UiServer.from_args(args).plan()
    if plan is None or not plan.remote:
        return None, None, problems
    why = _two_factor_problem()
    if why:
        return None, None, [why]
    tls = None
    if plan.tls_cert:
        try:
            tls = tls_context(plan.tls_cert, plan.tls_key)
        except (OSError, ssl.SSLError) as exc:
            return None, None, [f"--tls-cert/--tls-key can't be used: {exc}"]
    return RemoteAuth(plan, home(), store=require_keychain), tls, []


def _two_factor_problem() -> str | None:
    """Why the UI login's two-factor secret can't be read (None: it can)."""
    from .surfaces.remote import login_status

    try:
        require_keychain()
    except KeychainUnavailableError as exc:
        return f"{exc}; the UI's two-factor secret is kept there"
    status = login_status(home(), require_keychain)
    if not status.secret_found:
        why = status.extra[0] if status.extra else "it isn't there"
        kept = status.login.kept_in if status.login else "the secret store"
        return f"the UI's two-factor secret can't be read from {kept}: {why}"
    return None


def ui_gateway(args: argparse.Namespace) -> tuple[Any, list[str]]:
    """`opentrader ui --gateway-socket PATH`: one customer's UI behind the hosted gateway
    (opentrader-hosted), which starts it with a secret in OPENTRADER_INSTANCE_SECRET. Returns
    an InstanceAuth, or None and every reason it may not start."""
    from .surfaces.remote import (
        INSTANCE_SECRET_ENV,
        MIN_INSTANCE_SECRET,
        InstanceAuth,
        login_problem,
        server_plan,
    )

    # read once and unset, so the signal loop and MCP servers it starts never have it
    secret = os.environ.pop(INSTANCE_SECRET_ENV, "")
    if len(secret) < MIN_INSTANCE_SECRET:
        return None, [f"--gateway-socket is for the hosted gateway; it sets {INSTANCE_SECRET_ENV}"]
    plan, problems = server_plan(
        "127.0.0.1",
        0,
        behind_proxy=True,
        public_url=args.public_url,
        allowed_hosts=args.allowed_host or (),
        login_ready=lambda: login_problem(home()),
    )
    if plan is None:
        return None, problems
    why = _two_factor_problem()
    if why:
        return None, [why]
    return InstanceAuth(plan, home(), secret=secret, store=require_keychain), []


def ui_login(action: str) -> int:
    """`opentrader ui login setup|reset|show`: the one user who signs in to the UI on your
    own server. Nothing here prints a password, a hash or the two-factor secret, except
    the secret once, at setup, for the authenticator app."""
    from .surfaces import remote as r

    folder = home()
    path = folder / r.LOGIN_FILE
    if action == "show":
        status = r.login_status(folder, _store_or_none)
        if status.login is None:
            print(f"No UI login: {status.problem}.")
            print("Set one up with `opentrader ui login setup`.")
            return 1 if status.problem and "doesn't exist" not in status.problem else 0
        login = status.login
        found = {True: "found", False: "NOT found", None: "not checked"}[status.secret_found]
        print(f"UI login: {login.username}, set up {login.created}")
        print(f"  {path} ({status.mode})" if MODES_APPLY else f"  {path}")
        print(f"  password: scrypt (n={login.password.get('n')}), never stored in the clear")
        every = f"TOTP, {r.DIGITS} digits every {r.STEP}s"
        print(f"  two-factor: {every}; secret in {login.kept_in} ({found})")
        for line in status.extra:
            print(f"  {line}")
        print(f"  signed in now: {_plural(status.sessions, 'session', 'sessions')}")
        return 0
    if action == "reset":
        try:
            old = r.load_login(path)
        except r.LoginError:
            old = None  # a broken file is removed as well
        if old is None and not path.exists():
            print("No UI login to reset.")
            return 0
        who = old.username if old is not None else "an unreadable login"
        if not _confirm(f"Delete the UI login ({who}) and sign out every session? [y/N] "):
            print("Nothing changed.")
            return 1
        path.unlink(missing_ok=True)
        (folder / r.SESSIONS_FILE).unlink(missing_ok=True)
        try:
            require_keychain().delete_password(KEYRING_SERVICE, r.TOTP_KEY)
        except Exception:
            pass  # nothing saved there, or no store: the login file is what counts
        print("Deleted. Every session is signed out; the UI on your server takes no sign-in")
        print("until you run `opentrader ui login setup` again (and add the new code to your")
        print("authenticator app: the old one stops working).")
        return 0
    return _ui_login_setup(folder)


def _store_or_none() -> Any:
    return require_keychain()


def _ui_login_setup(folder: Path) -> int:
    import shutil
    import subprocess

    from .surfaces import remote as r

    path = folder / r.LOGIN_FILE
    try:
        existing = r.load_login(path)
    except r.LoginError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if existing is not None:
        print(
            f"error: a UI login is set up already ({existing.username}); run `opentrader ui "
            "login reset` first to replace it",
            file=sys.stderr,
        )
        return 1
    try:
        store = require_keychain()
    except KeychainUnavailableError as exc:
        print(f"error: {exc}; the two-factor secret is kept there", file=sys.stderr)
        return 1
    print("One user signs in to the UI on your own server: a username, a password and a")
    print("code from an authenticator app. The password is stored only as a scrypt hash.")
    try:
        username = input("Username: ").strip()
        if not r.USERNAME.match(username):
            print("error: a username is letters, digits and . _ @ -", file=sys.stderr)
            return 2
        password = getpass.getpass(f"Password (hidden, at least {r.MIN_PASSWORD} characters): ")
        why = r.password_problem(username, password)
        if why:
            print(f"error: {why}", file=sys.stderr)
            return 2
        if getpass.getpass("Password again: ") != password:
            print("error: the two passwords differ; nothing was saved", file=sys.stderr)
            return 2
        secret = r.new_totp_secret()
        uri = r.otpauth_uri(secret, username)
        print("\nAdd this account to your authenticator app (1Password, Aegis, Google")
        print("Authenticator...): scan the code, or open the link, or type the key.")
        if shutil.which("qrencode"):  # a QR code in the terminal, when qrencode is there
            subprocess.run(["qrencode", "-t", "ANSIUTF8"], input=uri.encode(), check=False)
        print(f"  {uri}")
        print("  key: " + " ".join(secret[i : i + 4] for i in range(0, len(secret), 4)))
        print("Keep this terminal's scrollback private: anyone with the key can make codes.")
        step = None
        for _ in range(3):
            code = input("Code from the app, to check it: ").strip().replace(" ", "")
            step, _reused = r.match_step(r.secret_bytes(secret), code, clock.time(), 0)
            if step is not None:
                break
            print("That code doesn't match. Is the phone's clock right? Try the next one.")
        if step is None:
            print("error: no code matched; nothing was saved", file=sys.stderr)
            return 1
    except (EOFError, KeyboardInterrupt):
        print("\ncancelled; nothing was saved")
        return 1
    try:
        store.set_password(KEYRING_SERVICE, r.TOTP_KEY, secret)
    except Exception as exc:
        print(f"error: the two-factor secret couldn't be saved: {exc}", file=sys.stderr)
        return 1
    login = r.new_login(username, password, step, store_name(store))
    r.save_login(path, login)
    (folder / r.SESSIONS_FILE).unlink(missing_ok=True)  # no session outlives a new login
    print(f"Saved: {path} (0600) holds the password's hash; the two-factor secret is in")
    print(f"{login.kept_in}. That code is used up: sign in with the next one.")
    print("Start it with `opentrader ui --host 0.0.0.0 --tls-cert ... --tls-key ...`, or")
    print("`--behind-proxy --public-url https://...` behind Caddy (see docs/self-hosting.md).")
    return 0


def serve_ui(args: argparse.Namespace, journal_path: str | None) -> int:
    from .surfaces.web import WebServer, login_key

    if not journal_path or journal_path == ":memory:":
        print(
            "error: the UI reads the journal; set --journal or OPENTRADER_JOURNAL", file=sys.stderr
        )
        return 2
    if args.gateway_socket:
        tls = None
        remote, problems = ui_gateway(args)
    else:
        remote, tls, problems = ui_remote(args)
    if problems:
        for text in problems:
            print(f"error: {text}", file=sys.stderr)
        print("the UI did not start; nothing listens", file=sys.stderr)
        return 2
    app = build_ui(args, journal_path, remote)
    if remote is None:
        # the same key every run, so the link and open tabs survive a restart
        app.key, note = login_key(home() / "ui.key", new=args.new_key)
        if note:
            print(note)
    host = remote.plan.host if remote is not None else "127.0.0.1"
    try:
        if args.gateway_socket:
            server = WebServer(app, unix=args.gateway_socket)
        elif remote is None:
            server = WebServer(app, args.port)  # 127.0.0.1, as ever
        else:
            server = WebServer(app, args.port, host=host, tls=tls)
    except OSError as exc:
        where = args.gateway_socket or f"{host}:{args.port}"
        print(f"error: can't listen on {where}: {exc}", file=sys.stderr)
        return 2
    server.start()
    if app.runner is not None:
        # so the loop's ticket alerts can link to this UI's inbox (never with the key)
        env = {UI_PORT_ENV: str(server.port)}
        if remote is not None:
            env[UI_URL_ENV] = remote.plan.url(server.port)
        app.runner.env = {**(app.runner.env or {}), **env}
        app.runner.start()
        print("signal loop started: signals become inbox tickets (see Activity in the UI)")
    print(f"opentrader UI at {server.login_url}")
    if args.gateway_socket:
        print(f"behind the hosted gateway, on {args.gateway_socket} · Ctrl-C stops")
    elif remote is not None:
        how = "TLS here" if tls is not None else f"TLS at the proxy, from {remote.plan.public_url}"
        print(
            f"on your own server: listening on {host}:{server.port} ({how}); sign in with "
            "your username, password and a code. Live approvals want a fresh code · Ctrl-C "
            "stops"
        )
    else:
        print(
            "the link carries the UI's key (the same each run; `opentrader ui --new-key` makes "
            "a new one and locks open tabs); only this machine can open it · Ctrl-C stops"
        )
    if not args.no_browser and remote is None:
        import webbrowser

        webbrowser.open(server.login_url)

    def stopped(signum: int, frame: Any) -> None:
        raise KeyboardInterrupt  # so the signal loop stops with the UI

    import signal

    signal.signal(signal.SIGTERM, stopped)
    try:
        while True:
            clock.sleep(3600)
    except KeyboardInterrupt:
        print("\nstopped")
        return 0
    finally:
        if app.runner is not None:
            app.runner.stop()
        server.stop()


def main(argv: list[str] | None = None) -> int:
    apply_settings()  # the model and keys `opentrader setup` saved, where the env has none
    parser = argparse.ArgumentParser(prog="opentrader")
    parser.add_argument("--version", action="version", version=f"opentrader {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)
    state = home()
    risk_default = os.environ.get("OPENTRADER_RISK", str(state / "risk.toml"))
    journal_default = os.environ.get("OPENTRADER_JOURNAL", str(state / "journal.db"))

    setup_cmd = sub.add_parser(
        "setup", help="start here: pick a model, check the paper account, try a first chat"
    )
    setup_cmd.add_argument("--model", help="use this provider:model instead of picking one")
    setup_cmd.add_argument(
        "--skip-check", action="store_true", help="don't check the model, account and data"
    )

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
    chat_cmd.add_argument("--desk", help=DESK_HELP)
    chat_cmd.add_argument(
        "--data",
        default=os.environ.get("OPENTRADER_DATA") or None,
        help="market data connector: yfinance, csv, alpaca or ibkr (env OPENTRADER_DATA; default: "
        "the broker's own data if it has any, else yfinance)",
    )
    chat_cmd.add_argument(
        "--broker",
        default=os.environ.get("OPENTRADER_BROKER") or DEFAULT_BROKER,
        help="broker account: paper (the simulator), alpaca:paper, ibkr:paper, "
        "alpaca:live, ibkr:live or schwab:live (env OPENTRADER_BROKER)",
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
        "--token-budget",
        type=_whole_number,
        default=os.environ.get("OPENTRADER_TOKEN_BUDGET") or DEFAULT_TOKEN_BUDGET,
        help="stop the chat after the model has used this many tokens; 0 for no limit "
        f"(env OPENTRADER_TOKEN_BUDGET, default {DEFAULT_TOKEN_BUDGET:,})",
    )
    chat_cmd.add_argument(
        "--journal",
        default=journal_default,
        help="SQLite journal file; empty string for in-memory (env OPENTRADER_JOURNAL)",
    )
    chat_cmd.add_argument("--reviewer", metavar="MODEL", help=REVIEWER_HELP)

    connect_cmd = sub.add_parser("connect", help="save a connector's keys to the OS keychain")
    connect_cmd.add_argument("ref", help="connector and account label, such as alpaca:paper")
    connect_cmd.add_argument(
        "--no-check", action="store_true", help="save without calling the service first"
    )
    connect_cmd.add_argument(
        "--oauth", action="store_true", help="sign in at the broker instead of pasting keys"
    )
    connect_cmd.add_argument(
        "--paste", action="store_true", help="with --oauth: paste the address the browser ends on"
    )
    connect_cmd.add_argument(
        "--oauth-port", type=int, default=oauth.DEFAULT_PORT, help="with --oauth: callback port"
    )
    connect_cmd.add_argument(
        "--oauth-app", action="store_true", help="operator: save the OAuth app's id and secret"
    )
    connect_cmd.add_argument("--journal", default=journal_default)
    disconnect_cmd = sub.add_parser("disconnect", help="remove a connector's saved keys")
    disconnect_cmd.add_argument("ref", help="the same ref given to connect, such as alpaca:paper")
    connectors_cmd = sub.add_parser("connectors", help="list installed connectors or check one")
    connectors_cmd.add_argument(
        "--check",
        action="append",
        metavar="REF",
        help="check a connector account's credentials with one real call; can repeat",
    )

    mcp_cmd = sub.add_parser("mcp", help="tools from MCP servers listed in mcp.toml")
    mcp_sub = mcp_cmd.add_subparsers(dest="mcp_command")
    mcp_sub.add_parser("list", help="start each server and show its tools and their tiers")
    mcp_secret_cmd = mcp_sub.add_parser("secret", help="save a server's ${NAME} in the keychain")
    mcp_secret_cmd.add_argument("server")
    mcp_secret_cmd.add_argument("name", help="the NAME in ${NAME}")
    mcp_secret_cmd.add_argument("--delete", action="store_true", help="remove it instead")
    mcp_add_cmd = mcp_sub.add_parser("add", help="add a known server, such as robinhood")
    mcp_add_cmd.add_argument("preset", help=", ".join(sorted(MCP_PRESETS)))
    mcp_login_cmd = mcp_sub.add_parser("login", help="sign in to an oauth = true server")
    mcp_login_cmd.add_argument("server")
    mcp_logout_cmd = mcp_sub.add_parser("logout", help="forget a server's sign-in")
    mcp_logout_cmd.add_argument("server")
    mcp_call_cmd = mcp_sub.add_parser("call", help="run one tool by hand")
    mcp_call_cmd.add_argument("server")
    mcp_call_cmd.add_argument("tool", help="the server's own tool name, such as search_news")
    mcp_call_cmd.add_argument("arguments", nargs="?", default="{}", help="a JSON object")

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

    live_cmd = sub.add_parser("live", help="list, enable or disable live trading per account")
    live_cmd.add_argument("--journal", default=journal_default)
    live_sub = live_cmd.add_subparsers(dest="live_command")
    live_on = live_sub.add_parser("enable", help="turn on live trading for one account")
    live_on.add_argument("ref", help="the live broker account, such as alpaca:live")
    live_on.add_argument(
        "--max-order",
        default=str(DEFAULT_LIVE_MAX_ORDER),
        help=f"largest order in dollars (default {DEFAULT_LIVE_MAX_ORDER}, "
        f"at most {HARD_LIVE_MAX_ORDER})",
    )
    live_on.add_argument(
        "--max-orders-per-day",
        default=str(DEFAULT_LIVE_ORDERS_PER_DAY),
        help=f"orders a day (default {DEFAULT_LIVE_ORDERS_PER_DAY})",
    )
    live_off = live_sub.add_parser("disable", help="turn live trading off for one account")
    live_off.add_argument("ref")

    sub.add_parser("playbooks", help="list installed playbooks (desk personas)")
    sub.add_parser("skills", help="list installed skills")
    pack_cmd = sub.add_parser("pack", help="share playbooks, skills and desks as a .zip")
    pack_sub = pack_cmd.add_subparsers(dest="pack_command")
    pack_export = pack_sub.add_parser("export", help="write installed items into a pack")
    pack_export.add_argument("name", help="the pack's name, such as my-swing")
    pack_export.add_argument("--playbook", action="append", help="a playbook (repeatable)")
    pack_export.add_argument("--skill", action="append", help="a skill (repeatable)")
    pack_export.add_argument("--desk", action="append", help="a desk (repeatable)")
    pack_export.add_argument("--description", help="one line on what it's for")
    pack_export.add_argument("-o", "--output", help="the .zip to write (default NAME.zip)")
    pack_export.add_argument("--force", action="store_true", help="write over the file")
    pack_show = pack_sub.add_parser("show", help="what a pack holds, without installing it")
    pack_show.add_argument("source", help="a .zip file or an https link")
    pack_install = pack_sub.add_parser("install", help="check a pack, then install it")
    pack_install.add_argument("source", help="a .zip file or an https link")
    pack_install.add_argument("--yes", action="store_true", help="don't ask before installing")
    pack_install.add_argument(
        "--replace",
        action="store_true",
        help="install over items you already have (what it replaces is gone for good)",
    )
    pack_sub.add_parser("list", help="installed packs")
    pack_remove = pack_sub.add_parser("remove", help="take out what a pack installed")
    pack_remove.add_argument("name")
    sub.add_parser("desks", help="list desks: a lead trader and the specialists it can ask")

    doctor_cmd = sub.add_parser("doctor", help="check the model, broker, data and settings")
    doctor_cmd.add_argument(
        "--model", help=f"model to test (default: env OPENTRADER_MODEL, else {DEFAULT_MODEL})"
    )
    doctor_cmd.add_argument(
        "--broker", default=os.environ.get("OPENTRADER_BROKER") or DEFAULT_BROKER
    )
    doctor_cmd.add_argument("--data", default=os.environ.get("OPENTRADER_DATA") or None)
    doctor_cmd.add_argument("--data-dir", help="folder of <SYMBOL>.csv files, for --data csv")
    doctor_cmd.add_argument("--symbol", default="SPY", help="symbol to fetch a quote for")
    doctor_cmd.add_argument("--risk", default=risk_default)
    doctor_cmd.add_argument("--journal", default=journal_default)
    doctor_cmd.add_argument(
        "--paper-state",
        default=os.environ.get("OPENTRADER_PAPER_STATE", str(state / "paper.json")),
    )
    doctor_cmd.add_argument(
        "--skip-model",
        action="store_true",
        help="skip the model calls, the reviewer's too (they cost a few tokens)",
    )
    doctor_cmd.add_argument("--reviewer", metavar="MODEL", help="reviewer model to test")
    doctor_cmd.add_argument("--desk", help="also check this desk and each of its roles' models")
    doctor_cmd.add_argument(
        "--config", default=str(automation_path()), help="automation TOML, for [[notify]]"
    )
    doctor_cmd.add_argument(
        "--host",
        default=os.environ.get("OPENTRADER_UI_HOST") or "127.0.0.1",
        help="the UI's --host, to check it as on your own server (env OPENTRADER_UI_HOST)",
    )
    doctor_cmd.add_argument("--tls-cert", default=os.environ.get("OPENTRADER_TLS_CERT") or None)
    doctor_cmd.add_argument("--tls-key", default=os.environ.get("OPENTRADER_TLS_KEY") or None)
    doctor_cmd.add_argument(
        "--behind-proxy",
        action="store_true",
        default=os.environ.get("OPENTRADER_BEHIND_PROXY", "").lower() in ("1", "true", "yes"),
    )
    doctor_cmd.add_argument("--public-url", default=os.environ.get("OPENTRADER_PUBLIC_URL") or None)
    sub.add_parser("halt", help="block every new order (kill switch)")
    sub.add_parser("resume", help="lift the kill switch")
    risk_cmd = sub.add_parser("risk", help="show the risk limits in force")
    risk_cmd.add_argument("--risk", default=risk_default)
    risk_cmd.add_argument("--playbook", help="show the limits as this playbook tightens them")
    usage_cmd = sub.add_parser("usage", help="this month's model usage and its caps")
    usage_cmd.add_argument("--journal", default=journal_default)
    report_cmd = sub.add_parser("report", help="closed trades, win rate and P&L from the journal")
    report_cmd.add_argument("--journal", default=journal_default)
    report_cmd.add_argument("--days", type=float, default=30, help="look back this far (0: all)")
    report_cmd.add_argument("--account", help="only this account, such as alpaca:paper")
    report_cmd.add_argument("--playbook", help="only trades opened under this playbook")
    report_cmd.add_argument("-n", "--limit", type=int, default=20, help="recent trades to list")
    journal_cmd = sub.add_parser("journal", help="show recent proposals, checks and orders")
    journal_cmd.add_argument("--journal", default=journal_default)
    journal_cmd.add_argument("-n", "--limit", type=int, default=30)
    journal_cmd.add_argument("--ticket", help="show every event for one ticket")
    journal_cmd.add_argument("--all", action="store_true", help="include model turns and tool runs")

    def desk_flags(cmd: argparse.ArgumentParser, *, copy: bool = False) -> None:
        """`copy`: a subcommand's copy of its parent's flags, with no defaults of its own,
        so a flag given before the subcommand isn't overwritten."""

        def given(value: Any) -> Any:
            return argparse.SUPPRESS if copy else value

        cmd.add_argument(
            "--broker", default=given(os.environ.get("OPENTRADER_BROKER") or DEFAULT_BROKER)
        )
        cmd.add_argument("--data", default=given(os.environ.get("OPENTRADER_DATA") or None))
        cmd.add_argument(
            "--data-dir", default=given(None), help="folder of <SYMBOL>.csv files, for --data csv"
        )
        cmd.add_argument(
            "--paper-state",
            default=given(os.environ.get("OPENTRADER_PAPER_STATE", str(state / "paper.json"))),
        )
        cmd.add_argument("--risk", default=given(risk_default))
        cmd.add_argument("--reviewer", metavar="MODEL", default=given(None), help=REVIEWER_HELP)

    signal_cmd = sub.add_parser("signal", help="hand the agent a trade idea to look at")
    signal_cmd.add_argument("side", choices=["buy", "sell"])
    signal_cmd.add_argument("symbol")
    signal_cmd.add_argument("--entry", help="suggested entry price")
    signal_cmd.add_argument("--stop", help="suggested stop-loss")
    signal_cmd.add_argument("--target", action="append", help="price target; can repeat")
    signal_cmd.add_argument("--note", help="anything else the agent should know")
    signal_cmd.add_argument("--journal", default=journal_default)
    run_cmd = sub.add_parser(
        "run", help="handle signals and scheduled jobs unattended; orders wait in the inbox"
    )
    desk_flags(run_cmd)
    run_cmd.add_argument(
        "--model",
        help="model for every signal and job in this run, overriding automation.toml "
        f"(default: the file's model, then the playbook's, env OPENTRADER_MODEL, {DEFAULT_MODEL})",
    )
    run_cmd.add_argument("--journal", default=journal_default)
    run_cmd.add_argument("--config", default=str(automation_path()), help="automation TOML")
    run_cmd.add_argument("--once", action="store_true", help="one pass, then exit")
    run_cmd.add_argument(
        "--webhook",
        type=_listen_address,
        metavar="[HOST:]PORT",
        help="also take TradingView alerts on this port (host 127.0.0.1 unless given)",
    )
    run_cmd.add_argument(
        "--every",
        type=_pass_interval,
        default=30,
        help="seconds between passes, up to 1800 (default 30)",
    )
    alerts_cmd = sub.add_parser("alerts", help="TradingView alerts that can send signals")
    alerts_cmd.add_argument("--journal", default=journal_default)
    alerts_sub = alerts_cmd.add_subparsers(dest="alerts_command")
    alert_add = alerts_sub.add_parser("add", help="create an alert and show its secret once")
    alert_add.add_argument("name", help="lowercase letters, digits and dashes")
    alert_add.add_argument("--symbol", action="append", help="only these tickers; repeat or commas")
    alert_add.add_argument("--side", choices=["buy", "sell"], default="buy")
    alert_add.add_argument("--note", help="a reminder of what the alert watches for")
    alert_revoke = alerts_sub.add_parser("revoke", help="turn an alert's secret off")
    alert_revoke.add_argument("name")
    for cmd in (alert_add, alert_revoke):
        cmd.add_argument("--journal", default=argparse.SUPPRESS)
    chats_cmd = sub.add_parser("chats", help="list the chats a Telegram or Discord connector sees")
    chats_cmd.add_argument("ref", help="such as telegram-user:me or discord:main")
    parse_cmd = sub.add_parser("parse", help="show how a chat message would be read as a call")
    parse_cmd.add_argument("text", help="the message, in quotes")
    parse_cmd.add_argument(
        "--crypto", action="store_true", help="read it as a source with crypto = true would"
    )
    ui_cmd = sub.add_parser(
        "ui", help="open the desk in your browser (this machine, or your own server)"
    )
    desk_flags(ui_cmd)
    ui_cmd.add_argument(
        "--model", help="model for the chat pane (default: as for `opentrader chat`)"
    )
    ui_cmd.add_argument("--playbook", default=os.environ.get("OPENTRADER_PLAYBOOK") or None)
    ui_cmd.add_argument("--desk", help="the chat pane's desk (pick another in the chat)")
    ui_cmd.add_argument(
        "--token-budget",
        type=_whole_number,
        default=os.environ.get("OPENTRADER_TOKEN_BUDGET") or DEFAULT_TOKEN_BUDGET,
        help="tokens one chat may use before you start a new one; 0 for no limit",
    )
    ui_cmd.add_argument("--journal", default=journal_default)
    ui_cmd.add_argument("--port", type=_whole_number, default=8700, help="default 8700")
    ui_cmd.add_argument("--no-browser", action="store_true", help="print the link only")
    ui_cmd.add_argument(
        "--new-key",
        action="store_true",
        help="make a new login key: the old link and signed-in tabs stop working",
    )
    ui_cmd.add_argument(
        "--no-signals",
        action="store_true",
        help="don't run the signal loop; use this when `opentrader run` runs on its own",
    )
    ui_cmd.add_argument("--config", default=str(automation_path()), help="automation TOML")
    ui_cmd.add_argument(
        "--every",
        type=_pass_interval,
        default=30,
        help="seconds between the signal loop's passes, up to 1800 (default 30)",
    )
    remote_flags = ui_cmd.add_argument_group(
        "your own server", "any address but 127.0.0.1 needs a login (`ui login setup`) and TLS"
    )
    remote_flags.add_argument(
        "--host",
        default=os.environ.get("OPENTRADER_UI_HOST") or "127.0.0.1",
        help="address to listen on (env OPENTRADER_UI_HOST; default 127.0.0.1, this machine)",
    )
    remote_flags.add_argument(
        "--tls-cert",
        default=os.environ.get("OPENTRADER_TLS_CERT") or None,
        help="serve https with this PEM certificate (env OPENTRADER_TLS_CERT)",
    )
    remote_flags.add_argument(
        "--tls-key",
        default=os.environ.get("OPENTRADER_TLS_KEY") or None,
        help="and this PEM private key (env OPENTRADER_TLS_KEY)",
    )
    remote_flags.add_argument(
        "--behind-proxy",
        action="store_true",
        default=os.environ.get("OPENTRADER_BEHIND_PROXY", "").lower() in ("1", "true", "yes"),
        help="a TLS proxy (such as Caddy) is in front; needs --public-url",
    )
    remote_flags.add_argument(
        "--public-url",
        default=os.environ.get("OPENTRADER_PUBLIC_URL") or None,
        help="the https:// address browsers open (env OPENTRADER_PUBLIC_URL)",
    )
    remote_flags.add_argument(
        "--trusted-proxy",
        action="append",
        metavar="ADDRESS",
        help="the proxy's address or network, whose X-Forwarded-For is read; can repeat "
        "(env OPENTRADER_TRUSTED_PROXY, comma-separated; default 127.0.0.1)",
    )
    remote_flags.add_argument(
        "--allowed-host",
        action="append",
        metavar="NAME[:PORT]",
        help="another name the UI answers to; can repeat (env OPENTRADER_ALLOWED_HOSTS)",
    )
    remote_flags.add_argument(
        "--gateway-socket",
        metavar="PATH",
        help="serve on this unix socket, behind the hosted gateway (opentrader-hosted starts it)",
    )
    ui_sub = ui_cmd.add_subparsers(dest="ui_command")
    ui_login_cmd = ui_sub.add_parser("login", help="the sign-in for the UI on your own server")
    ui_login_sub = ui_login_cmd.add_subparsers(dest="login_command", required=True)
    ui_login_sub.add_parser("setup", help="make the one user: password and two-factor codes")
    ui_login_sub.add_parser("reset", help="delete the login and sign out every session")
    ui_login_sub.add_parser("show", help="who it is and where it's kept (never a secret)")
    bt_cmd = sub.add_parser(
        "backtest", help="test a strategy or past signals on price history, with your limits"
    )
    bt_cmd.add_argument(
        "strategy", help="sma-cross, breakout, rsi-dip or signals; `list` shows their settings"
    )
    bt_cmd.add_argument("symbols", nargs="*", help="tickers (for signals: default all named)")
    bt_cmd.add_argument("--start", type=_day, help="first day, YYYY-MM-DD (default 3 years ago)")
    bt_cmd.add_argument("--end", type=_day, help="last day (default today)")
    bt_cmd.add_argument(
        "--set", action="append", metavar="KEY=VALUE", help="a strategy setting; can repeat"
    )
    bt_cmd.add_argument(
        "--equity", type=_backtest_money, default=Decimal(100000), help="default 100000"
    )
    bt_cmd.add_argument("--playbook", default=os.environ.get("OPENTRADER_PLAYBOOK") or None)
    bt_cmd.add_argument("--slippage-bps", type=_backtest_money, default=Decimal(5))
    bt_cmd.add_argument("--fee", type=_backtest_money, default=Decimal(0), help="per order")
    bt_cmd.add_argument("--source", help="signals: only calls whose source contains this")
    bt_cmd.add_argument("--author", help="signals: only calls posted by this name")
    bt_cmd.add_argument(
        "--signals-file", help="signals: a CSV of date,symbol,side,entry,stop,target"
    )
    bt_cmd.add_argument("-n", "--limit", type=int, default=20, help="trades to list")
    bt_cmd.add_argument("--save", action="store_true", help="keep the result for the web UI")
    bt_cmd.add_argument("--journal", default=journal_default)
    bt_cmd.add_argument("--broker", default=os.environ.get("OPENTRADER_BROKER") or DEFAULT_BROKER)
    bt_cmd.add_argument("--data", default=os.environ.get("OPENTRADER_DATA") or None)
    bt_cmd.add_argument("--data-dir", help="folder of <SYMBOL>.csv files, for --data csv")
    bt_cmd.add_argument("--risk", default=risk_default)
    options_cmd = sub.add_parser("options", help="show a stock's option chain")
    options_cmd.add_argument("symbol", help="the stock, such as AAPL")
    options_cmd.add_argument("--expiry", type=_day, help="YYYY-MM-DD (default: the nearest)")
    options_cmd.add_argument("--right", choices=["call", "put", "both"], default="both")
    options_cmd.add_argument("--strikes", type=int, default=8, help="per side, near the price")
    options_cmd.add_argument(
        "--broker", default=os.environ.get("OPENTRADER_BROKER") or DEFAULT_BROKER
    )
    options_cmd.add_argument("--data", default=os.environ.get("OPENTRADER_DATA") or None)
    options_cmd.add_argument("--data-dir", help=argparse.SUPPRESS)
    ch_cmd = sub.add_parser("challenge", help="paper challenges: a goal with rules, scored")
    ch_sub = ch_cmd.add_subparsers(dest="challenge_command")
    ch_start = ch_sub.add_parser("start", help="start a challenge on the paper account")
    ch_start.add_argument("name", help="such as october-swing")
    ch_start.add_argument("--goal", type=_percent, default=Decimal(5), help="gain to reach, in %%")
    ch_start.add_argument("--days", type=int, default=30, help="how long it runs")
    ch_start.add_argument(
        "--max-drawdown",
        type=_percent,
        default=Decimal(5),
        help="fail past this fall from the high, %% (0: none)",
    )
    ch_start.add_argument(
        "--max-risk",
        type=_percent,
        default=Decimal(2),
        help="most one trade may risk, %% (0: none)",
    )
    ch_start.add_argument("--no-stop", action="store_true", help="allow buys without a stop-loss")
    ch_start.add_argument("--playbook", help="count only trades made with this playbook")
    ch_status = ch_sub.add_parser("status", help="how a challenge stands (default: running ones)")
    ch_status.add_argument("name", nargs="?")
    ch_stop = ch_sub.add_parser("stop", help="end a challenge early; it is scored as it stands")
    ch_stop.add_argument("name")
    ch_list = ch_sub.add_parser("list", help="every challenge and how it went")
    # the broker: a start reads its equity, status its equity now; before or after the subcommand
    desk_flags(ch_cmd)
    ch_cmd.add_argument("--journal", default=journal_default)
    for c in (ch_start, ch_status, ch_stop, ch_list):
        desk_flags(c, copy=True)
        c.add_argument("--journal", default=argparse.SUPPRESS)
    ch_cmd.set_defaults(name=None)
    brief_cmd = sub.add_parser("brief", help="show the morning brief now, or send it")
    desk_flags(brief_cmd)
    brief_cmd.add_argument("--journal", default=journal_default)
    brief_cmd.add_argument("--config", default=str(automation_path()), help="automation TOML")
    brief_cmd.add_argument(
        "--send", action="store_true", help="also send it to every [[notify]] with a brief time"
    )
    notify_cmd = sub.add_parser(
        "notify", help="list where alerts go ([[notify]] in automation.toml), or send a test"
    )
    notify_cmd.add_argument("--config", default=str(automation_path()), help="automation TOML")
    notify_cmd.add_argument("--journal", default=journal_default)
    notify_sub = notify_cmd.add_subparsers(dest="notify_command")
    notify_sub.add_parser("list", help="each destination and the alerts it gets")
    notify_test = notify_sub.add_parser("test", help="send a test message to each, or to one")
    notify_test.add_argument("ref", nargs="?", help="only this destination, such as slack:desk")
    for cmd in notify_sub.choices.values():  # these also work after the action
        cmd.add_argument("--config", default=argparse.SUPPRESS)
        cmd.add_argument("--journal", default=argparse.SUPPRESS)
    jobs_cmd = sub.add_parser("jobs", help="list scheduled jobs from the automation file")
    jobs_cmd.add_argument("--config", default=str(automation_path()))
    jobs_cmd.add_argument("--journal", default=journal_default)
    inbox_cmd = sub.add_parser("inbox", help="tickets from unattended runs, waiting for you")
    inbox_cmd.add_argument("--journal", default=journal_default)
    inbox_cmd.add_argument("--all", action="store_true", help="include approved and expired")
    inbox_sub = inbox_cmd.add_subparsers(dest="inbox_command")
    approve_cmd = inbox_sub.add_parser("approve", help="check a ticket again and place it")
    approve_cmd.add_argument("ticket")
    approve_cmd.add_argument(
        "--yes", action="store_true", help="place it without asking again if it still passes"
    )
    desk_flags(approve_cmd)
    decline_cmd = inbox_sub.add_parser("decline", help="drop a ticket")
    decline_cmd.add_argument("ticket")
    for cmd in (approve_cmd, decline_cmd):  # --journal also works after the action
        cmd.add_argument("--journal", default=argparse.SUPPRESS)

    args = parser.parse_args(argv)
    if args.command == "setup":
        paper_default = os.environ.get("OPENTRADER_PAPER_STATE", str(state / "paper.json"))

        def check(model: str) -> int:
            return doctor(
                model,
                os.environ.get("OPENTRADER_DATA") or None,
                None,
                os.environ.get("OPENTRADER_BROKER") or DEFAULT_BROKER,
                risk_default,
                journal_default,
                paper_state=paper_default,
            )

        return setup(args.model, check=check, skip_check=args.skip_check)
    if args.command == "chat":
        paper = str(Path(args.paper_state).expanduser()) if args.paper_state else None
        journal = str(Path(args.journal).expanduser()) if args.journal else None
        risk = str(Path(args.risk).expanduser()) if args.risk else None
        return chat(
            args.model,
            args.data,
            args.data_dir,
            paper,
            risk,
            journal,
            args.broker,
            args.playbook,
            args.token_budget,
            args.reviewer,
            args.desk,
        )
    if args.command == "connect":
        if args.oauth_app:
            return connect_oauth_app(args.ref)
        if args.oauth:
            path = str(Path(args.journal).expanduser()) if args.journal else ""
            return connect_oauth(args.ref, path, paste=args.paste, port=args.oauth_port)
        return connect(args.ref, check=not args.no_check)
    if args.command == "disconnect":
        return disconnect(args.ref)
    if args.command == "connectors":
        return check_connectors(args.check) if args.check else list_connectors()
    if args.command == "mcp":
        if args.mcp_command == "secret":
            return mcp_secret(args.server, args.name, args.delete)
        if args.mcp_command == "call":
            return mcp_call(args.server, args.tool, args.arguments)
        if args.mcp_command == "add":
            return mcp_add(args.preset)
        if args.mcp_command in ("login", "logout"):
            return mcp_login(args.server, logout=args.mcp_command == "logout")
        return list_mcp()
    if args.command == "live":
        path = str(Path(args.journal).expanduser()) if args.journal else ""
        return live_accounts(path, args)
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
    if args.command == "pack":
        return pack_command(args)
    if args.command == "desks":
        return list_desks()
    if args.command == "doctor":
        return doctor(
            args.model,
            args.data,
            args.data_dir,
            args.broker,
            str(Path(args.risk).expanduser()) if args.risk else None,
            str(Path(args.journal).expanduser()) if args.journal else None,
            args.symbol,
            args.skip_model,
            str(Path(args.paper_state).expanduser()) if args.paper_state else None,
            reviewer_model=args.reviewer,
            desk_name=args.desk,
            automation=args.config,
            server=UiServer.from_args(args),
        )
    if args.command == "halt":
        return halt()
    if args.command == "resume":
        return resume()
    if args.command == "risk":
        return show_risk(str(Path(args.risk).expanduser()) if args.risk else None, args.playbook)
    if args.command == "usage":
        return show_usage(_path(args.journal))
    if args.command == "report":
        path = str(Path(args.journal).expanduser()) if args.journal else ""
        if not (args.days >= 0 and math.isfinite(args.days)):
            print("error: --days must be zero or more", file=sys.stderr)
            return 2
        return show_report(path, args.days, args.account, args.playbook, args.limit)
    if args.command == "journal":
        path = str(Path(args.journal).expanduser()) if args.journal else ""
        return show_journal(path, args.limit, args.ticket, args.all)
    if args.command == "chats":
        return list_chats(args.ref)
    if args.command == "options":
        return show_options(args)
    if args.command == "backtest":
        if args.strategy == "list":
            return list_strategies()
        return run_backtest_cmd(args)
    if args.command == "parse":
        return show_parse(args.text, args.crypto)
    if args.command in (
        "signal",
        "alerts",
        "run",
        "jobs",
        "inbox",
        "brief",
        "ui",
        "notify",
        "challenge",
    ):
        journal_path = _path(args.journal)
        if args.command == "challenge":
            return challenge_command(args, journal_path)
        if args.command == "notify":
            return notify_command(args, journal_path)
        if args.command == "ui":
            if getattr(args, "ui_command", None) == "login":
                return ui_login(args.login_command)
            return serve_ui(args, journal_path)
        if args.command == "brief":
            return show_brief(args, journal_path)
        if args.command == "alerts":
            if args.alerts_command == "add":
                return add_alert(args, journal_path)
            if args.alerts_command == "revoke":
                return revoke_alert(journal_path, args.name)
            return list_alerts(journal_path)
        if args.command == "signal":
            return add_signal(args, journal_path)
        if args.command == "run":
            return run_automation(args, journal_path)
        if args.command == "jobs":
            return list_jobs(args.config, journal_path)
        if args.inbox_command == "approve":
            return approve_inbox(args, journal_path)
        if args.inbox_command == "decline":
            return decline_inbox(journal_path, args.ticket)
        return show_inbox(journal_path, args.all)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
