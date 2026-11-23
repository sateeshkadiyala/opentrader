"""What every command shares: defaults, the tool registry, opening connectors, asking
for approval, and the journal's event handler."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, tzinfo
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any, Literal

from ..builtin import BUILTIN_CONNECTORS
from ..connectors import (
    ConnectorOffError,
    ConnectorRef,
    ConnectorRegistry,
    MissingCredentialsError,
    UnknownConnectorError,
    resolve_credentials,
)
from ..connectors.mcp import (
    McpConfigError,
    McpServerConfig,
    load_mcp_config,
    read_server_file,
    shared_bridge,
)
from ..connectors.tools import broker_tools, market_data_tools
from ..core.paths import home, strategy_home, strategy_names
from ..core.ports import BrokerPort, MarketDataPort, Port
from ..core.spreads import describe_intent, describe_legs, limit_words, risk_words
from ..governance import (
    GATE_APPROVED,
    OrderGate,
    StandingRule,
    Ticket,
    is_live_ref,
    trade_tools,
)
from ..governance.calendar import MARKET_TZ
from ..governance.usage import hosted
from ..journal import Journal
from ..models.gateway import AssistantTurn, ToolCall
from ..playbooks import Library, load_library
from ..playbooks.extras import BUILTIN_PLUGIN, Extras, load_extras
from ..playbooks.extras import SUFFIX as EXTRA_SUFFIX
from ..playbooks.loader import ENTRY_POINT_GROUP as PLAYBOOKS_GROUP
from ..playbooks.packs import PackError, installed_packs
from ..plugins.desk import Off, read_desk, what_is_off
from ..plugins.host import (
    SHIPPED_DIR,
    YOURS,
    find_packages,
    pack_id,
    package_ids,
)
from ..plugins.manifest import ManifestError, read_manifest
from ..runtime.engine import (
    EventHandler,
    ToolRun,
)
from ..teams import Consult, TeamLibrary, load_teams
from ..tools import BUILTIN_TOOLS, ToolRegistry, ToolSpec
from ..triggers import (
    AutomationConfig,
)
from ..triggers.news import News
from ..triggers.scans import Scan

DEFAULT_MODEL = "anthropic:claude-sonnet-5-5"
DEFAULT_DATA = "yfinance"
DEFAULT_BROKER = "paper"
REVIEWER_HELP = (
    "ask this model (provider:model) about each order ticket before you approve it, for this "
    "session, in place of [reviewer] model in risk.toml; the mode stays risk.toml's"
)
TEAM_HELP = (
    "a team: the agent you talk to leads it and can ask its specialists, such as a researcher "
    "and a risk manager (see `opentrader teams`)"
)
EXIT_WORDS = {"exit", "quit", ":q"}
SETUP_INSTEAD = "run `opentrader setup` to pick another model"


def halt_path() -> Path:
    return home() / "HALT"


def mcp_path() -> Path:
    """The MCP bridge's server list (env OPENTRADER_MCP, default ~/.opentrader/mcp.toml)."""
    return Path(os.environ.get("OPENTRADER_MCP") or home() / "mcp.toml").expanduser()


PLUGIN_MCP_DIR = "mcp"  # ~/.opentrader/mcp/NAME.toml: servers packs installed


def plugin_mcp_servers(warn: Callable[[str], None] | None = None) -> list[McpServerConfig]:
    """The MCP servers plugins on this desk bring: each file a pack installed in
    ~/.opentrader/mcp/. One whose pack is off this desk isn't read; one no pack installed is
    left out (yours go in mcp.toml); a hosted desk runs no plugin's program."""
    folder = home() / PLUGIN_MCP_DIR
    if not folder.is_dir():
        return []
    say = warn or (lambda text: print(f"warning: {text}", file=sys.stderr))
    try:
        packs = installed_packs(home())
    except PackError:
        packs = {}
    owners = {rel: pack_id(name) for name, e in packs.items() for rel in e.get("paths", [])}
    off = desk_off()
    out = []
    for path in sorted(folder.glob("*.toml")):
        owner = owners.get(f"{PLUGIN_MCP_DIR}/{path.name}")
        if owner is None:
            say(f"{path} isn't from a pack, so it isn't used; put your own servers in mcp.toml")
            continue
        if off.plugin_of(PLUGIN_MCP_DIR, path.stem) is not None:
            continue
        try:
            server = read_server_file(path, owner)
        except McpConfigError as exc:
            say(f"MCP server from {owner} is off: {exc}")
            continue
        if server.command and hosted():
            say(f"MCP server {server.name} from {owner} is off: a hosted desk runs no programs")
            continue
        out.append(server)
    return out


def mcp_servers(warn: Callable[[str], None] | None = None) -> list[McpServerConfig]:
    """Every MCP server on this desk: yours in mcp.toml, then the ones plugins bring."""
    return load_mcp_config(mcp_path(), plugin_mcp_servers(warn))


def mcp_tools() -> list[Callable[..., Any]]:
    """Tools from the MCP servers on this desk. A broken file or a server that will not start
    is a warning, not a reason to refuse the chat: trading works without them."""
    path = mcp_path()
    if not path.exists() and not (home() / PLUGIN_MCP_DIR).is_dir():
        return []
    try:
        bridge = shared_bridge(path, home() / "logs", load=mcp_servers)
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


def desk_off() -> Off:
    """What this desk turns off (desk.toml). An unreadable desk file raises DeskFileError,
    which stops the command rather than turning every plugin on."""
    desk = read_desk(strategy_home())
    if desk.plugins is None:
        return Off()
    try:
        packs = installed_packs(home())
    except PackError:
        packs = {}  # `opentrader plugins` reports it; no pack can be told apart from yours
    return what_is_off(desk, find_packages(), packs)


def connector_registry() -> ConnectorRegistry:
    """Every connector on this desk. One whose plugin is off is never imported, and opening
    it says which plugin to turn on."""
    off = desk_off()
    connectors = ConnectorRegistry()
    for cls in BUILTIN_CONNECTORS:
        connector = cls()
        if connector.descriptor.id not in off.connectors:
            connectors.register(connector)
    connectors.discover(skip=off.skips)
    connectors.off.update(off.connectors)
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
    if isinstance(exc, ConnectorOffError):
        return str(exc)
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
            journal.record("team_consult", data.to_payload())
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


def _plugin_eps(off: Off) -> list[Any]:
    return [ep for ep in entry_points(group=PLAYBOOKS_GROUP) if not off.skips(ep)]


def library() -> Library:
    """The playbooks and skills on this desk: none from a plugin that is off."""
    off = desk_off()
    lib = load_library(home(), eps=_plugin_eps(off), builtin=off.builtin_library is None)
    for name in [n for n, s in lib.skills.items() if off.plugin_of("skills", n)]:
        del lib.skills[name]
    for name in [n for n, p in lib.playbooks.items() if off.plugin_of("playbooks", n)]:
        del lib.playbooks[name]
    for err in lib.errors:
        print(f"warning: {err}", file=sys.stderr)
    return lib


def extras() -> Extras:
    """The commands, watchlists and automations on this desk: none from a plugin that is off."""
    off = desk_off()
    try:
        packs = installed_packs(home())
    except PackError:
        packs = {}
    owners = {
        str(rel): pack_id(name) for name, entry in packs.items() for rel in entry.get("paths", [])
    }
    ids = package_ids(find_packages())

    def pack_of(kind_dir: str, name: str) -> str | None:
        return owners.get(f"{kind_dir}/{name}{EXTRA_SUFFIX[kind_dir]}")

    def plugin_of(ep: Any) -> str | None:
        dist = getattr(ep, "dist", None)
        return ids.get(dist.name) if dist is not None else None

    found = load_extras(
        home(),
        eps=_plugin_eps(off),
        builtin=None if off.builtin_library else BUILTIN_PLUGIN,
        plugin_of=plugin_of,
        pack_of=pack_of,
    )
    found.drop(off.plugin_of)
    for err in found.errors:
        print(f"warning: {err}", file=sys.stderr)
    return found


def plugin_ids() -> set[str]:
    """Every plugin installed here, on this desk or not, from manifests alone."""
    found = {YOURS, BUILTIN_PLUGIN}
    for path in SHIPPED_DIR.glob("*.toml"):
        try:
            found.add(read_manifest(path).id)
        except ManifestError:
            continue
    found.update(package_ids(find_packages()).values())
    try:
        found.update(pack_id(name) for name in installed_packs(home()))
    except PackError:
        pass
    return found


def desk_jobs(config: AutomationConfig, extra: Extras | None = None) -> AutomationConfig:
    """The jobs that run on this desk: one an automation added is skipped while its plugin is
    off or gone, and a job's watchlist is added to its prompt."""
    desk = read_desk(strategy_home())
    known = plugin_ids()
    extra = extra if extra is not None else extras()
    jobs = []
    for job in config.jobs:
        if job.plugin and job.plugin not in known:
            print(
                f"warning: job {job.name} skipped: its plugin {job.plugin} isn't installed; "
                f"take it out with `opentrader automations remove {job.name}`",
                file=sys.stderr,
            )
            continue
        if job.plugin and not desk.has(job.plugin):
            print(
                f"warning: job {job.name} skipped: its plugin {job.plugin} is off this desk "
                f"(`opentrader plugins enable {job.plugin}`)",
                file=sys.stderr,
            )
            continue
        if job.watchlist:
            listed = extra.watchlists.get(job.watchlist)
            if listed is None:
                print(
                    f"warning: job {job.name} skipped: it needs the {job.watchlist} watchlist, "
                    "which isn't on this desk",
                    file=sys.stderr,
                )
                continue
            job = replace(job, prompt=f"{job.prompt}\n\n{listed.line()}")
        jobs.append(job)
    return replace(config, jobs=tuple(jobs))


def desk_scans(config: AutomationConfig, extra: Extras | None = None) -> list[Scan]:
    """The scans that run on this strategy, each with its watchlist's symbols added; one whose
    watchlist isn't on the strategy is skipped with a warning."""
    from ..triggers.scans import with_watchlists

    if not config.scans:
        return []
    extra = extra if extra is not None else extras()

    def symbols(name: str) -> tuple[str, ...] | None:
        listed = extra.watchlists.get(name)
        return None if listed is None else tuple(listed.symbols)

    scans, warnings = with_watchlists(config.scans, symbols)
    for warning in warnings:
        print(f"warning: {warning}", file=sys.stderr)
    return scans


def desk_news(config: AutomationConfig, extra: Extras | None = None) -> list[News]:
    """The news feeds that run on this strategy, each with its watchlist's symbols added."""
    from ..triggers.news import with_watchlists

    if not config.news:
        return []
    extra = extra if extra is not None else extras()

    def symbols(name: str) -> tuple[str, ...] | None:
        listed = extra.watchlists.get(name)
        return None if listed is None else tuple(listed.symbols)

    feeds, warnings = with_watchlists(config.news, symbols)
    for warning in warnings:
        print(f"warning: {warning}", file=sys.stderr)
    return feeds


def team_library() -> TeamLibrary:
    """The teams on this desk: none from a plugin that is off."""
    off = desk_off()
    lib = load_teams(home(), eps=_plugin_eps(off), builtin=off.builtin_library is None)
    for name in [n for n in lib.teams if off.plugin_of("teams", n)]:
        del lib.teams[name]
    for err in lib.errors:
        print(f"warning: {err}", file=sys.stderr)
    return lib


class SetupError(Exception):
    """A setting that stops a session from starting, such as a bad risk file."""


def automation_path() -> Path:
    """This strategy's schedule, sources and alerts (env OPENTRADER_AUTOMATION)."""
    return Path(os.environ.get("OPENTRADER_AUTOMATION") or strategy_home() / "automation.toml")


def every_automation_path() -> list[Path]:
    """Every strategy's automation.toml (just OPENTRADER_AUTOMATION's, when that is set),
    for what spans strategies, such as taking out a removed pack's jobs."""
    if os.environ.get("OPENTRADER_AUTOMATION"):
        return [automation_path()]
    return [strategy_home(name) / "automation.toml" for name in strategy_names()]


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


def _path(value: str | None) -> str | None:
    return str(Path(value).expanduser()) if value else None


def loop_zone() -> tzinfo | None:
    """The zone of the signal loop's time stamps: New York in a loop the UI started, as its
    Activity page says (TZ does that too, but Windows ignores it), else this computer's."""
    from ..surfaces.runner import PARENT_ENV

    return MARKET_TZ if os.environ.get(PARENT_ENV) else None


def _stamp() -> str:
    return datetime.now(loop_zone()).strftime("%H:%M:%S")


UI_PORT_ENV = "OPENTRADER_UI_PORT"  # set by `opentrader ui` for the loop it starts


UI_URL_ENV = "OPENTRADER_UI_URL"  # and, on your own server, its public address


def ui_inbox_url() -> str | None:
    """The web UI's Signals page, when the UI started this loop and so its port is known.
    Never the login key: the link opens it in a browser that is already signed in."""
    url = os.environ.get(UI_URL_ENV, "")
    if url.startswith("https://"):
        return url.rstrip("/") + "/signals"
    port = os.environ.get(UI_PORT_ENV, "")
    return f"http://127.0.0.1:{port}/signals" if port.isdigit() and port != "0" else None
