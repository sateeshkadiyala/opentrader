"""The `opentrader` command's arguments: every subcommand and its flags."""

from __future__ import annotations

import argparse
import os
from decimal import Decimal
from pathlib import Path
from typing import Any

from .. import __version__
from ..connectors import (
    oauth,
)
from ..core.paths import home
from ..governance import (
    HARD_MAX_AUTO_NOTIONAL,
)
from ..governance.live import DEFAULT_MAX_ORDER as DEFAULT_LIVE_MAX_ORDER
from ..governance.live import DEFAULT_MAX_ORDERS_PER_DAY as DEFAULT_LIVE_ORDERS_PER_DAY
from ..governance.live import HARD_MAX_ORDER as HARD_LIVE_MAX_ORDER
from ..runtime.engine import (
    DEFAULT_TOKEN_BUDGET,
)
from ..triggers.config import DAYS
from .accounts import MCP_PRESETS, _pass_interval, _whole_number
from .alerts import _listen_address
from .common import DEFAULT_BROKER, DEFAULT_MODEL, REVIEWER_HELP, TEAM_HELP, automation_path
from .results import _backtest_money, _day, _percent


def defaults() -> tuple[Path, str, str]:
    """The opentrader home, and the risk file and journal the commands default to."""
    state = home()
    risk_default = os.environ.get("OPENTRADER_RISK", str(state / "risk.toml"))
    journal_default = os.environ.get("OPENTRADER_JOURNAL", str(state / "journal.db"))
    return state, risk_default, journal_default


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="opentrader")
    parser.add_argument("--version", action="version", version=f"opentrader {__version__}")
    parser.add_argument(
        "--strategy",
        dest="strategy_name",
        metavar="NAME",
        help="work on this strategy (env OPENTRADER_STRATEGY; `opentrader strategy` lists them)",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    state, risk_default, journal_default = defaults()

    setup_cmd = sub.add_parser(
        "setup", help="start here: pick a model, check the paper account, try a first chat"
    )
    setup_cmd.add_argument("--model", help="use this provider:model instead of picking one")
    setup_cmd.add_argument(
        "--skip-check", action="store_true", help="don't check the model, account and data"
    )
    setup_cmd.add_argument("--kit", help="set up this starter kit (opentrader kits lists them)")
    setup_cmd.add_argument(
        "--no-kit", action="store_true", help="skip the starter kit: the built-in paper account"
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
        help="a persona with its own skills and tighter limits (env OPENTRADER_PLAYBOOK)",
    )
    chat_cmd.add_argument("--team", "--desk", dest="team", help=TEAM_HELP)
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

    live_cmd = sub.add_parser(
        "live", help="list, enable or disable real money per strategy and account"
    )
    live_cmd.add_argument("--journal", default=journal_default)
    live_sub = live_cmd.add_subparsers(dest="live_command")
    live_on = live_sub.add_parser(
        "enable", help="turn on real money for this strategy (--strategy) on one account"
    )
    live_on.add_argument("ref", help="the live broker account, such as alpaca:live")
    live_on.add_argument("--strategy", dest="live_strategy", help="default: the current one")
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
    live_off = live_sub.add_parser(
        "disable", help="turn real money off for this strategy (--strategy) on one account"
    )
    live_off.add_argument("ref")
    live_off.add_argument("--strategy", dest="live_strategy", help="default: the current one")
    live_off.add_argument("--all", action="store_true", help="for every strategy on that account")

    sub.add_parser("playbooks", help="list installed playbooks (trading personas)")
    sub.add_parser("skills", help="list installed skills")
    pack_cmd = sub.add_parser("pack", help="share playbooks, skills and teams as a .zip")
    pack_sub = pack_cmd.add_subparsers(dest="pack_command")
    pack_export = pack_sub.add_parser("export", help="write installed items into a pack")
    pack_export.add_argument("name", help="the pack's name, such as my-swing")
    pack_export.add_argument("--playbook", action="append", help="a playbook (repeatable)")
    pack_export.add_argument("--skill", action="append", help="a skill (repeatable)")
    pack_export.add_argument(
        "--team", "--desk", dest="team", action="append", help="a team (repeatable)"
    )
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
    pack_install.add_argument(
        "--allow-looser",
        action="store_true",
        help="with --yes: install even if it loosens a playbook or team you use now",
    )
    pack_install.add_argument("--risk", default=risk_default, help=argparse.SUPPRESS)
    pack_sub.add_parser("list", help="installed packs")
    pack_remove = pack_sub.add_parser("remove", help="take out what a pack installed")
    pack_remove.add_argument("name")
    sub.add_parser(
        "teams",
        aliases=["desks"],
        help="list teams: a lead trader and the specialists it can ask",
    )
    plugins_cmd = sub.add_parser(
        "plugins", help="what's installed, which plugin brought it, and what it can do"
    )
    plugins_sub = plugins_cmd.add_subparsers(dest="plugins_command")
    plugins_sub.add_parser("list", help="every plugin (the default)")
    plugins_info = plugins_sub.add_parser("info", help="one plugin in full")
    plugins_info.add_argument("plugin", help="its id, from opentrader plugins")
    plugins_on = plugins_sub.add_parser("enable", help="put a plugin on this desk")
    plugins_on.add_argument("plugin")
    plugins_off = plugins_sub.add_parser("disable", help="take a plugin off this desk")
    plugins_off.add_argument("plugin")
    plugins_new = plugins_sub.add_parser(
        "new", help="start a plugin: a connector package that already passes its tests, or a pack"
    )
    plugins_new.add_argument("name", help="lowercase letters, digits and dashes")
    plugins_new.add_argument(
        "--kind",
        choices=["connector", "pack"],
        default="connector",
        help="connector: Python code for a broker, data feed, signal source or notifier; "
        "pack: playbooks, skills, commands and the like, text only (default connector)",
    )
    plugins_new.add_argument(
        "--ports",
        default="market_data",
        help="a connector's ports, comma-separated: broker, market_data, signals, notifier "
        "(default market_data)",
    )
    plugins_new.add_argument("--dir", default=".", help="where to make its folder (default here)")
    plugins_check = plugins_sub.add_parser(
        "check", help="check a plugin you're writing the way opentrader will read it"
    )
    plugins_check.add_argument("path", nargs="?", default=".", help="its folder (default here)")
    plugins_check.add_argument("--no-tests", action="store_true", help="don't run its tests")
    plugins_pack = plugins_sub.add_parser(
        "pack", help="check a plugin, then make its .zip (a pack) or wheel (a package)"
    )
    plugins_pack.add_argument("path", nargs="?", default=".", help="its folder (default here)")
    plugins_pack.add_argument("--out", help="where to write it (default dist/ in the folder)")
    plugins_pack.add_argument("--no-tests", action="store_true", help="don't run its tests")
    strat_cmd = sub.add_parser(
        "strategy",
        help="your strategies: each its own account, playbook, plugins and schedule",
    )
    strat_sub = strat_cmd.add_subparsers(dest="strategy_command")
    strat_sub.add_parser("list", help="every strategy, and which one commands work on")
    strat_new = strat_sub.add_parser("new", help="make a strategy, on paper money")
    strat_new.add_argument("name", help="lower case letters, digits and dashes")
    strat_new.add_argument("--template", help="set it up from a starter kit (opentrader kits)")
    strat_new.add_argument("--copy", metavar="STRATEGY", help="copy another strategy's setup")
    strat_new.add_argument("--account", help="the paper account it trades on, such as alpaca:paper")
    strat_new.add_argument("--use", action="store_true", help="and work on it from now on")
    strat_new.add_argument("--journal", default=journal_default, help=argparse.SUPPRESS)
    strat_archive = strat_sub.add_parser(
        "archive", help="put a strategy away; its trades stay in the journal"
    )
    strat_archive.add_argument("name")
    strat_archive.add_argument("--journal", default=journal_default, help=argparse.SUPPRESS)
    strat_account = strat_sub.add_parser(
        "account", help="move a strategy to another account (real money stays off)"
    )
    strat_account.add_argument("name")
    strat_account.add_argument("ref", help="the account, such as alpaca:paper or alpaca:live")
    strat_account.add_argument("--journal", default=journal_default, help=argparse.SUPPRESS)
    strat_use = strat_sub.add_parser("use", help="pick the strategy commands work on")
    strat_use.add_argument("name", help="a strategy, or main")
    strat_show = strat_sub.add_parser("show", help="one strategy's account, plugins and jobs")
    strat_show.add_argument("name", nargs="?", help="default: the one commands work on")
    kits_cmd = sub.add_parser(
        "kits", help="starter kits: a desk for one way of trading, with a readiness checklist"
    )
    kits_sub = kits_cmd.add_subparsers(dest="kits_command")
    kits_sub.add_parser("list", help="every kit, and the checklist of yours (the default)")
    kits_show = kits_sub.add_parser("show", help="one kit's readiness checklist")
    kits_show.add_argument("kit")
    kits_use = kits_sub.add_parser("use", help="set a kit up on this desk")
    kits_use.add_argument("kit")
    sub.add_parser("commands", help="the /commands you can type in chat")
    lists_cmd = sub.add_parser("watchlists", help="your watchlists, or one in full")
    lists_cmd.add_argument("name", nargs="?")
    autos = sub.add_parser(
        "automations", help="scheduled jobs plugins offer, and adding one to automation.toml"
    )
    autos.add_argument("--config", default=str(automation_path()), help=argparse.SUPPRESS)
    autos_sub = autos.add_subparsers(dest="automations_command")
    autos_sub.add_parser("list", help="every automation on this desk (the default)")
    autos_add = autos_sub.add_parser("add", help="add one as a [[jobs]] entry")
    autos_add.add_argument("automation", help="its name, from opentrader automations")
    autos_add.add_argument("--name", help="the job's name (default: the automation's)")
    autos_add.add_argument("--at", help="HH:MM, New York time (default: the automation's)")
    autos_add.add_argument("--days", choices=DAYS)
    autos_rm = autos_sub.add_parser("remove", help="take a job an automation added back out")
    autos_rm.add_argument("job")

    scans = sub.add_parser("scans", help="backtest rules run on your symbols daily, as ideas")
    scans.add_argument("--config", default=str(automation_path()), help=argparse.SUPPRESS)
    scans_sub = scans.add_subparsers(dest="scans_command")
    scans_sub.add_parser("list", help="this strategy's scans (the default)")
    scan_add = scans_sub.add_parser("add", help="add a [[scans]] entry to automation.toml")
    scan_add.add_argument("name", help="lowercase letters, digits and dashes")
    scan_add.add_argument("--rule", required=True, help="sma-cross, breakout or rsi-dip")
    scan_add.add_argument("--symbols", action="append", help="tickers; repeat or use commas")
    scan_add.add_argument("--watchlist", help="scan this watchlist's symbols")
    scan_add.add_argument("--at", help="HH:MM, New York time (default 16:15)")
    scan_add.add_argument("--days", choices=DAYS)
    scan_add.add_argument("--set", action="append", help="the rule's settings, such as lookback=20")
    scan_rm = scans_sub.add_parser("remove", help="take a scan out")
    scan_rm.add_argument("name")
    scan_try = scans_sub.add_parser("try", help="run a scan now and show what it finds")
    scan_try.add_argument("name")
    scan_try.add_argument("--held", action="append", help="act as if you hold this symbol")
    scan_try.add_argument("--broker", default=os.environ.get("OPENTRADER_BROKER") or DEFAULT_BROKER)
    scan_try.add_argument("--data", default=os.environ.get("OPENTRADER_DATA") or None)
    scan_try.add_argument("--data-dir", help="folder of <SYMBOL>.csv files, for --data csv")

    news = sub.add_parser("news", help="news feeds: headlines about your symbols, as ideas")
    news.add_argument("--config", default=str(automation_path()), help=argparse.SUPPRESS)
    news_sub = news.add_subparsers(dest="news_command")
    news_sub.add_parser("list", help="this strategy's news feeds (the default)")
    news_add = news_sub.add_parser("add", help="add a [[news]] feed to automation.toml")
    news_add.add_argument("name", help="lowercase letters, digits and dashes")
    news_add.add_argument(
        "--from",
        dest="source",
        required=True,
        choices=["alpaca", "rss", "sec"],
        help="alpaca (your Alpaca keys), rss (--url) or sec (EDGAR filings)",
    )
    news_add.add_argument("--symbols", action="append", help="tickers; repeat or use commas")
    news_add.add_argument("--watchlist", help="read news about this watchlist's symbols")
    news_add.add_argument("--url", help="rss: the feed's address")
    news_add.add_argument("--account", help="alpaca: whose keys (default alpaca:paper)")
    news_add.add_argument("--form", action="append", help="sec: 8-K, 4 and the like")
    news_add.add_argument("--user-agent", help='sec: "Your Name you@example.com"')
    news_add.add_argument("--keyword", action="append", help="only headlines mentioning one")
    news_rm = news_sub.add_parser("remove", help="take a news feed out")
    news_rm.add_argument("name")
    news_try = news_sub.add_parser("try", help="read a feed now and show what it finds")
    news_try.add_argument("name")
    news_try.add_argument("--broker", default=os.environ.get("OPENTRADER_BROKER") or DEFAULT_BROKER)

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
    doctor_cmd.add_argument(
        "--team",
        "--desk",
        dest="team",
        help="also check this team and each of its roles' models",
    )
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
    smoke_cmd = sub.add_parser(
        "smoke",
        help="a real round trip on a paper account: test orders placed and canceled, a model turn",
    )
    smoke_cmd.add_argument(
        "--broker", default=os.environ.get("OPENTRADER_BROKER") or DEFAULT_BROKER
    )
    smoke_cmd.add_argument("--data", default=os.environ.get("OPENTRADER_DATA") or None)
    smoke_cmd.add_argument("--data-dir", help="folder of <SYMBOL>.csv files, for --data csv")
    smoke_cmd.add_argument("--symbol", default="SPY", help="symbol the test orders are for")
    smoke_cmd.add_argument(
        "--model", help=f"model to test (default: env OPENTRADER_MODEL, else {DEFAULT_MODEL})"
    )
    smoke_cmd.add_argument("--risk", default=risk_default)
    smoke_cmd.add_argument(
        "--paper-state",
        default=os.environ.get("OPENTRADER_PAPER_STATE", str(state / "paper.json")),
    )
    smoke_cmd.add_argument("--skip-model", action="store_true", help="skip the model turn")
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
    ui_cmd.add_argument(
        "--team", "--desk", dest="team", help="the chat pane's team (pick another in the chat)"
    )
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
    return parser
