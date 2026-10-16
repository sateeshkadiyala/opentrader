"""`opentrader` command line: `chat` with the agent, plus `halt`, `resume`, `risk` and `journal`."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .builtin import BUILTIN_CONNECTORS
from .connectors import ConnectorRef, ConnectorRegistry, resolve_credentials
from .connectors.tools import broker_tools, market_data_tools
from .core.ports import BrokerPort, MarketDataPort, Port
from .governance import GATE_APPROVED, OrderGate, RiskLimits, Ticket, trade_tools
from .journal import Journal, JournalEvent
from .models.gateway import AisuiteGateway, AssistantTurn, ToolCall
from .runtime.engine import Engine, EventHandler, Session, TierPolicy, ToolRun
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
    lines = [
        f"  Order ticket {ticket.ticket_id} ({ticket.mode} account {i.account_ref})",
        f"    {i.side.value.upper()} {qty} {i.instrument.symbol} {how}{est}",
    ]
    if i.rationale:
        lines.append(f"    Why: {i.rationale}")
    lines.append(f"    Risk checks: all {len(ticket.report.checks)} passed")
    return "\n".join(lines)


def ask_ticket(ticket: Ticket) -> bool:
    print("\n" + format_ticket(ticket))
    return _confirm("  Place this order? [y/N] ")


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


def chat(
    model: str,
    data_ref: str | None,
    data_dir: str | None,
    paper_state: str | None,
    risk_config: str | None = None,
    journal_path: str | None = None,
    broker_ref: str = DEFAULT_BROKER,
) -> int:
    try:
        limits = RiskLimits.load(Path(risk_config) if risk_config else None)
    except (ValueError, OSError) as exc:
        print(f"error: risk settings in {risk_config}: {exc}", file=sys.stderr)
        return 2
    journal = Journal(journal_path or ":memory:")
    journal.record("session_start", {"model": model, "data": data_ref, "limits": limits.describe()})
    data, broker = open_connectors(data_ref, data_dir, paper_state, broker_ref)
    gate = None
    if data is not None and broker is not None:
        gate = OrderGate(broker, data, journal, limits, ask_ticket, halt_path=halt_path())
        gate.sync()  # snapshot opening equity and pick up orders that filled while away
    engine = Engine(
        AisuiteGateway(),
        build_registry(data, broker, gate),
        TierPolicy(approver=ask_approval, gate_approved=GATE_APPROVED),
        on_event=journaling(journal, model, render),
    )
    session = Session(model=model)
    feed = (data_ref or "data") if data is not None else "no data"
    account = broker.account().account_ref if broker is not None else "no broker"
    print(f"opentrader {__version__} · {model} · {feed} · {account} · type 'exit' to quit")
    if halt_path().exists():
        print("trading is halted; run `opentrader resume` to allow orders again")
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


def show_risk(risk_config: str | None) -> int:
    path = Path(risk_config) if risk_config else None
    try:
        limits = RiskLimits.load(path)
    except (ValueError, OSError) as exc:
        print(f"error: risk settings in {risk_config}: {exc}", file=sys.stderr)
        return 2
    source = str(path) if path and path.exists() else "defaults (no risk file found)"
    print(f"risk limits from {source}")
    for name, value in limits.describe().items():
        print(f"  {name} = {value}")
    print(f"  halted = {'yes' if halt_path().exists() else 'no'}")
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
        default=os.environ.get("OPENTRADER_MODEL", DEFAULT_MODEL),
        help="aisuite model string, provider:model (env OPENTRADER_MODEL)",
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

    sub.add_parser("halt", help="block every new order (kill switch)")
    sub.add_parser("resume", help="lift the kill switch")
    risk_cmd = sub.add_parser("risk", help="show the risk limits in force")
    risk_cmd.add_argument("--risk", default=risk_default)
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
        return chat(args.model, args.data, args.data_dir, paper, risk, journal, args.broker)
    if args.command == "halt":
        return halt()
    if args.command == "resume":
        return resume()
    if args.command == "risk":
        return show_risk(str(Path(args.risk).expanduser()) if args.risk else None)
    if args.command == "journal":
        path = str(Path(args.journal).expanduser()) if args.journal else ""
        return show_journal(path, args.limit, args.ticket, args.all)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
