"""`opentrader` command line: `chat` with the agent, `connect` accounts, and the `connectors`,
`rules`, `playbooks`, `skills`, `teams`, `plugins`, `doctor`, `halt`, `resume`, `risk`, `report`
and `journal` commands, plus `signal`, `alerts`, `chats`, `parse`, `run`, `jobs`, `inbox`,
`brief` and `notify` for work done while nobody is watching.

Each group of commands has its own module here, `parser` builds the arguments, and `main`
below runs the one asked for."""

from __future__ import annotations

import math
import os
import sys
import time as clock
from pathlib import Path

from ..core.paths import MAIN, STRATEGY_ENV, StrategyError, home, strategy_home
from ..core.ports import Port
from ..firstrun import apply_settings, setup
from ..plugins.desk import DeskFileError
from .accounts import (
    check_connectors,
    connect,
    connect_oauth,
    connect_oauth_app,
    disconnect,
    key_status,
    list_connectors,
    list_mcp,
    mcp_add,
    mcp_call,
    mcp_login,
    mcp_secret,
)
from .alerts import (
    _listen_address,
    add_alert,
    list_alerts,
    list_chats,
    list_jobs,
    notify_command,
    revoke_alert,
    show_brief,
    show_parse,
    start_webhook,
)
from .automation import (
    SYNC_EVERY,
    _describe,
    add_signal,
    approve_inbox,
    decline_inbox,
    notify_pass,
    order_sync,
    place_ticket,
    run_automation,
    run_lock,
    show_inbox,
    tap_placer,
)
from .checks import PROVIDER_KEYS, Checkup, UiServer, _doctor_secrets, _doctor_usage, doctor
from .common import (
    DEFAULT_BROKER,
    UI_PORT_ENV,
    _confirm,
    _path,
    ask_ticket,
    automation_path,
    build_registry,
    format_ticket,
    halt_path,
    loop_zone,
    mcp_tools,
    open_connectors,
    ref_mode,
)
from .desk import build_desk, chat
from .extras import automations_command, list_commands, list_watchlists
from .library import list_playbooks, list_skills, list_teams, pack_command
from .parser import build_parser, defaults
from .plugins import plugins_command
from .results import (
    challenge_command,
    list_strategies,
    run_backtest_cmd,
    show_journal,
    show_options,
    show_report,
    summarize,
)
from .risk import (
    add_rule,
    halt,
    list_rules,
    live_accounts,
    resume,
    revoke_rule,
    show_risk,
    show_usage,
)
from .smoke import smoke
from .ui import UiConnectors, _read_snapshot, build_ui, serve_ui, ui_login, ui_snapshot

# what tests, the hosted package and evals reach through `opentrader.cli`
__all__ = [
    "Checkup",
    "PROVIDER_KEYS",
    "Port",
    "SYNC_EVERY",
    "UI_PORT_ENV",
    "UiConnectors",
    "UiServer",
    "_confirm",
    "_describe",
    "_doctor_secrets",
    "_doctor_usage",
    "_listen_address",
    "_read_snapshot",
    "approve_inbox",
    "ask_ticket",
    "automation_path",
    "build_desk",
    "build_registry",
    "build_ui",
    "chat",
    "clock",
    "connect_oauth",
    "doctor",
    "smoke",
    "format_ticket",
    "halt_path",
    "home",
    "key_status",
    "live_accounts",
    "loop_zone",
    "main",
    "mcp_tools",
    "notify_pass",
    "open_connectors",
    "order_sync",
    "place_ticket",
    "ref_mode",
    "run_lock",
    "start_webhook",
    "summarize",
    "tap_placer",
    "ui_snapshot",
]


def main(argv: list[str] | None = None) -> int:
    try:
        return _main(argv)
    except DeskFileError as exc:  # never fall back to every plugin on
        print(f"error: {exc}", file=sys.stderr)
        return 2


def _pick_strategy(argv: list[str] | None) -> None:
    """A --strategy NAME before the command picks the strategy, before anything reads the
    files that depend on it (settings, the parser's defaults)."""
    words = list(sys.argv[1:] if argv is None else argv)
    for i, word in enumerate(words):
        if not word.startswith("-"):
            return  # the command: what follows is its own
        if word == "--strategy" and i + 1 < len(words):
            os.environ[STRATEGY_ENV] = words[i + 1]
            return
        if word.startswith("--strategy="):
            os.environ[STRATEGY_ENV] = word.split("=", 1)[1]
            return


def _command_word(argv: list[str] | None) -> str | None:
    words = list(sys.argv[1:] if argv is None else argv)
    skip = False
    for word in words:
        if skip:
            skip = False
        elif word == "--strategy":
            skip = True
        elif not word.startswith("-"):
            return word
    return None


def _main(argv: list[str] | None) -> int:
    _pick_strategy(argv)
    try:
        strategy_home()  # an unknown strategy stops here, before anything is written
    except StrategyError as exc:
        if _command_word(argv) != "strategy":  # which still lists them, and can pick another
            print(f"error: {exc} (`opentrader strategy use main` goes back)", file=sys.stderr)
            return 2
        os.environ[STRATEGY_ENV] = MAIN  # this command reads main's settings
    apply_settings()  # the model and keys `opentrader setup` saved, where the env has none
    parser = build_parser()
    state, risk_default, journal_default = defaults()

    args = parser.parse_args(argv)
    args.raw_argv = list(sys.argv[1:] if argv is None else argv)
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

        from .kits import kit_steps

        return setup(
            args.model,
            check=check,
            skip_check=args.skip_check,
            kits=None if args.no_kit else kit_steps(),
            kit=args.kit,
        )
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
            args.team,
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
    if args.command in ("teams", "desks"):
        return list_teams()
    if args.command == "plugins":
        return plugins_command(args)
    if args.command == "strategy":
        from .strategies import strategy_command

        return strategy_command(args)
    if args.command == "kits":
        from .kits import kits_command

        return kits_command(args)
    if args.command == "commands":
        return list_commands()
    if args.command == "watchlists":
        return list_watchlists(args.name)
    if args.command == "automations":
        return automations_command(args)
    if args.command == "news":
        from .news import news_command

        return news_command(args)
    if args.command == "scans":
        from .scans import scans_command

        return scans_command(args)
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
            team_name=args.team,
            automation=args.config,
            server=UiServer.from_args(args),
        )
    if args.command == "smoke":
        return smoke(
            broker_ref=args.broker,
            data_ref=args.data,
            data_dir=args.data_dir,
            paper_state=_path(args.paper_state),
            risk_config=_path(args.risk),
            model=args.model,
            symbol=args.symbol,
            skip_model=args.skip_model,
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
