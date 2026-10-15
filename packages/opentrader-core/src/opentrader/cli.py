"""`opentrader` command line. Phase 0 ships one command: `opentrader chat`."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .builtin import BUILTIN_CONNECTORS
from .connectors import ConnectorRegistry
from .connectors.tools import broker_tools, market_data_tools
from .core.ports import BrokerPort, MarketDataPort
from .models.gateway import AisuiteGateway, ToolCall
from .runtime.engine import Engine, Session, TierPolicy, ToolRun
from .tools import BUILTIN_TOOLS, ToolRegistry, ToolSpec

DEFAULT_MODEL = "anthropic:claude-sonnet-5-5"
DEFAULT_DATA = "yfinance"
DEFAULT_PAPER_STATE = "~/.opentrader/paper.json"
EXIT_WORDS = {"exit", "quit", ":q"}


def build_registry(
    data: MarketDataPort | None = None, broker: BrokerPort | None = None
) -> ToolRegistry:
    registry = ToolRegistry()
    registry.register_all(BUILTIN_TOOLS)
    if data is not None:
        registry.register_all(market_data_tools(data))
    if broker is not None:
        registry.register_all(broker_tools(broker))
    return registry


def open_connectors(
    data_ref: str, data_dir: str | None, paper_state: str | None
) -> tuple[MarketDataPort | None, BrokerPort | None]:
    """Open the market data feed and the paper broker. Phase 0 trades on paper only."""
    connectors = ConnectorRegistry()
    for cls in BUILTIN_CONNECTORS:
        connectors.register(cls())
    connectors.discover()
    for err in connectors.discovery_errors:
        print(f"warning: plugin {err.entry_point} failed to load: {err.error}", file=sys.stderr)
    creds = {"directory": data_dir} if data_dir else {}
    try:
        data = connectors.open(data_ref, creds, "paper")
    except Exception as exc:
        print(
            f"warning: no market data ({exc}); quotes and the paper broker are off", file=sys.stderr
        )
        return None, None
    broker = connectors.open(
        "paper:main", {"state_path": paper_state} if paper_state else {}, "paper", market_data=data
    )
    return data, broker


def ask_approval(spec: ToolSpec, call: ToolCall) -> bool:
    print(f"\n  {spec.name} wants to run with {json.dumps(call.arguments)}")
    try:
        return input("  Approve? [y/N] ").strip().lower() in {"y", "yes"}
    except EOFError:
        return False


def render(kind: str, data: Any) -> None:
    if kind == "tool_start":
        print(f"  · {data.name}({json.dumps(data.arguments)})", file=sys.stderr)
    elif kind == "tool_end" and isinstance(data, ToolRun) and not data.ok:
        print(f"  · {data.call.name} failed: {data.result}", file=sys.stderr)
    elif kind == "thinking":
        print(data, file=sys.stderr)


def chat(model: str, data_ref: str, data_dir: str | None, paper_state: str | None) -> int:
    data, broker = open_connectors(data_ref, data_dir, paper_state)
    engine = Engine(
        AisuiteGateway(),
        build_registry(data, broker),
        TierPolicy(approver=ask_approval),
        on_event=render,
    )
    session = Session(model=model)
    feed = data_ref if data is not None else "no data"
    print(f"opentrader {__version__} · {model} · {feed} · paper account · type 'exit' to quit")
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
        print(f"\nopentrader> {result.text}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="opentrader")
    parser.add_argument("--version", action="version", version=f"opentrader {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)
    chat_cmd = sub.add_parser("chat", help="talk to the agent in this terminal")
    chat_cmd.add_argument(
        "--model",
        default=os.environ.get("OPENTRADER_MODEL", DEFAULT_MODEL),
        help="aisuite model string, provider:model (env OPENTRADER_MODEL)",
    )
    chat_cmd.add_argument(
        "--data",
        default=os.environ.get("OPENTRADER_DATA", DEFAULT_DATA),
        help="market data connector, for example yfinance or csv (env OPENTRADER_DATA)",
    )
    chat_cmd.add_argument("--data-dir", help="folder of <SYMBOL>.csv files, for --data csv")
    chat_cmd.add_argument(
        "--paper-state",
        default=os.environ.get("OPENTRADER_PAPER_STATE", DEFAULT_PAPER_STATE),
        help="file that keeps the paper account between runs; empty string for in-memory",
    )
    args = parser.parse_args(argv)
    if args.command == "chat":
        state = str(Path(args.paper_state).expanduser()) if args.paper_state else None
        return chat(args.model, args.data, args.data_dir, state)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
