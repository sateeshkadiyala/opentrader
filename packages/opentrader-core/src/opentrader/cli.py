"""`opentrader` command line. Phase 0 ships one command: `opentrader chat`."""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any

from . import __version__
from .models.gateway import AisuiteGateway, ToolCall
from .runtime.engine import Engine, Session, TierPolicy, ToolRun
from .tools import BUILTIN_TOOLS, ToolRegistry, ToolSpec

DEFAULT_MODEL = "anthropic:claude-sonnet-5-5"
EXIT_WORDS = {"exit", "quit", ":q"}


def build_registry() -> ToolRegistry:
    registry = ToolRegistry()
    registry.register_all(BUILTIN_TOOLS)
    return registry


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


def chat(model: str) -> int:
    engine = Engine(
        AisuiteGateway(), build_registry(), TierPolicy(approver=ask_approval), on_event=render
    )
    session = Session(model=model)
    print(f"opentrader {__version__} · {model} · type 'exit' to quit")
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
    args = parser.parse_args(argv)
    if args.command == "chat":
        return chat(args.model)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
