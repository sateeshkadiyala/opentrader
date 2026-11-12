"""`chat`, and the desk every agent session works with."""

from __future__ import annotations

import os
import sys
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

from .. import __version__
from ..backtest.tools import backtest_tools
from ..core.ports import BrokerPort, MarketDataPort
from ..governance import (
    GATE_APPROVED,
    OrderGate,
    Reviewer,
    RiskLimits,
    StandingRule,
    StandingRules,
    Ticket,
    sync_note,
)
from ..governance.usage import (
    MeteredGateway,
    UsageMeter,
    surface_for,
    usage_path,
)
from ..journal import Journal, results_tools
from ..models.gateway import AisuiteGateway, ToolCall
from ..playbooks import Playbook, PlaybookError, skill_tools, system_prompt
from ..playbooks.extras import Extras
from ..playbooks.tools import watchlist_tools
from ..runtime.engine import (
    DEFAULT_SYSTEM_PROMPT,
    DEFAULT_TOKEN_BUDGET,
    Engine,
    EventHandler,
    Session,
    TierPolicy,
)
from ..surfaces.chat import explain_error, missing_key
from ..teams import Consults, TeamConfig, TeamError, lead_prompt
from ..tools import ToolSpec
from ..triggers import (
    Inbox,
)
from .common import (
    DEFAULT_BROKER,
    DEFAULT_MODEL,
    EXIT_WORDS,
    SETUP_INSTEAD,
    SetupError,
    ask_approval,
    ask_ticket,
    build_registry,
    extras,
    halt_path,
    journaling,
    library,
    mcp_tools,
    open_connectors,
    render,
    show_auto_approval,
    team_library,
)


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
    team: TeamConfig | None = None  # `--team`: the specialists the lead can consult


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
    team_name: str | None = None,
) -> Desk:
    """A chat session, or with `queue` an unattended one whose tickets go to the inbox.
    `reviewer_model` (`--reviewer`) asks that model about each ticket in place of the one in
    risk.toml's [reviewer]; the mode still comes from risk.toml. `team_name` (`--team`) gives
    the lead an ask_<role> tool per specialist; the team's playbook and model apply unless
    the session names its own."""
    try:
        limits = RiskLimits.load(Path(risk_config) if risk_config else None)
    except (ValueError, OSError) as exc:
        raise SetupError(f"risk settings in {risk_config}: {exc}") from None
    team: TeamConfig | None = None
    if team_name:
        try:
            team = team_library().get(team_name)
        except TeamError as exc:
            raise SetupError(str(exc)) from None
        playbook_name = team_playbook(playbook_name, team.playbook)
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
            **({"team": team_name} if team else {}),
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
            team=team.name if team else None,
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
    watchlists = extras().watchlists
    if watchlists:
        registry.register_all(watchlist_tools(watchlists))
    registry.register_all(mcp_tools())
    every_tool = registry  # what a team's specialists pick their read-only tools from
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


def team_playbook(asked: str | None, teams: str | None) -> str | None:
    """The playbook a team's session runs: the one asked for (--playbook, or
    OPENTRADER_PLAYBOOK the person set), else the team's own. A kit's default playbook, which
    settings.toml put in OPENTRADER_PLAYBOOK, gives way to the team's."""
    from ..firstrun import from_settings

    if asked and teams and from_settings("OPENTRADER_PLAYBOOK"):
        if asked == os.environ.get("OPENTRADER_PLAYBOOK"):
            return teams
    return asked or teams


def commands_help(found: Extras) -> str:
    return found.help()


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
    team_name: str | None = None,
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
            team_name=team_name,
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
    print(
        f"opentrader {__version__} · {model} · {feed} · {account} · "
        "/help lists commands · type 'exit' to quit"
    )
    key = missing_key(model)
    if key:
        print(f"{key} is not set, so {model} can't answer: run `opentrader setup` to pick a model")
    if desk.team is not None:
        roles = ", ".join(f"{r.name} on {r.model or model}" for r in desk.team.roles)
        print(f"{desk.team.name} team: you talk to the lead, who can ask its {roles}")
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
        if text.startswith("/"):
            if text.strip().lower() in ("/", "/help", "/commands"):
                print(commands_help(extras()))
                continue
            try:
                text = extras().expand(text) or text
            except ValueError as exc:
                print(f"{exc}; /help lists the commands")
                continue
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
