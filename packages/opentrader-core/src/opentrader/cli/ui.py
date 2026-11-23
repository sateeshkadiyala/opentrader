"""`ui`: the web UI, on this computer or your own server, and its login."""

from __future__ import annotations

import argparse
import contextlib
import getpass
import io
import os
import sys
import textwrap
import threading
import time as clock
from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..backtest import (
    BacktestError,
    BacktestStore,
    parse_params,
    run_backtest,
)
from ..connectors import (
    KeychainUnavailableError,
    require_keychain,
)
from ..connectors.credentials import store_name
from ..connectors.mcp import (
    KEYRING_SERVICE,
    KeychainOAuthStore,
    shared_bridge,
)
from ..core.models import OrderIntent, OrderStatus, Side
from ..core.options import resolve_instrument
from ..core.paths import (
    MODES_APPLY,
    STRATEGY_ENV,
    home,
    strategy,
    strategy_home,
    strategy_names,
)
from ..core.ports import BrokerPort, MarketDataPort
from ..governance import (
    OrderGate,
    RiskLimits,
    Ticket,
)
from ..governance.calendar import MARKET_TZ
from ..governance.live import is_live_ref
from ..governance.usage import (
    usage_path,
)
from ..journal import Journal
from ..playbooks import load_library
from ..surfaces.web.frame import Strategies, StrategyCard
from ..teams import load_teams
from ..triggers import (
    AutomationConfig,
    Inbox,
)
from .accounts import key_status, live_enabled
from .alerts import send_tests
from .automation import tap_placer, ticket_changer
from .checks import Checkup, UiServer, _plural, doctor
from .common import (
    DEFAULT_BROKER,
    DEFAULT_MODEL,
    UI_PORT_ENV,
    UI_URL_ENV,
    SetupError,
    _confirm,
    _open,
    _path,
    connector_registry,
    extras,
    format_ticket,
    halt_path,
    library,
    mcp_path,
    mcp_servers,
    open_connectors,
)
from .desk import Desk, build_desk

if TYPE_CHECKING:
    from ..surfaces.strategy_ui import StrategyPanel
from .results import backtest_limits, open_data, summarize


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
    from ..builtin.paper import PaperBroker
    from ..surfaces.web import Snapshot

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
    from ..surfaces.web import Snapshot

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
    from ..surfaces.chat import ChatStore, WebChat
    from ..surfaces.runner import SignalRunner
    from ..surfaces.trading import UiTrader
    from ..surfaces.web import BacktestRequest, SymbolData, WebApp, read_symbol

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
            team_name=chat.team_name,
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
            ref = gate.broker.account().account_ref
            if gate.mode_for(ref) != "paper" and not live_ok:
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

    store = ChatStore(strategy_home() / "chats")
    models = [m for m in (args.model, os.environ.get("OPENTRADER_MODEL"), DEFAULT_MODEL) if m]
    models += [summary.model for summary in store.list() if summary.model]
    lib = load_library(home())
    teams = load_teams(home())

    def chat_model(model: str | None, playbook: str | None, team: str | None = None) -> str:
        """The model a chat's next reply goes to, as `build_desk` picks it."""
        config = teams.teams.get(team) if team else None
        book = lib.playbooks.get(playbook or (config.playbook if config else None) or "")
        return (
            model
            or args.model
            or (config.model if config is not None else None)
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
        # the loop of the strategy this UI shows, not every strategy's
        runner = SignalRunner(command, env={STRATEGY_ENV: strategy()})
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
        team=args.team,
        resolve_model=chat_model,
        expand=lambda text: extras().expand(text),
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

    from ..surfaces.mcp_ui import McpPanel

    mcp_file = mcp_path()
    mcp_panel = McpPanel(
        mcp_file,
        bridge=lambda: shared_bridge(mcp_file, home() / "logs", start=False, load=mcp_servers),
        store=KeychainOAuthStore(),
        open_browser=webbrowser.open,
        log_dir=home() / "logs",
        keychain=require_keychain,
        load=mcp_servers,
    )

    from ..surfaces.connectors_ui import ConnectorsPanel

    def connected(ref: str) -> None:
        desk_connectors.reset()
        charts.reset()

    connectors_panel = ConnectorsPanel(
        lambda: [args.broker, args.data],
        connector_registry,
        live_enabled=lambda ref: live_enabled(ref, journal_path),
        on_connected=connected,
    )

    from ..governance.usage import hosted
    from ..surfaces.market_ui import MarketPanel
    from .plugins import plugin_host, switch_plugin

    def switch(plugin_id: str, on: bool) -> tuple[bool, str]:
        return switch_plugin(plugin_host(), plugin_id, on)

    def add_automation(name: str, job_name: str, at: str, days: str) -> str:
        from ..triggers.config import days_words
        from ..triggers.jobsfile import JobsFileError, add_job
        from .extras import automation_job

        try:
            job = automation_job(extras(), name, job_name or None, at or None, days or None)
            add_job(Path(automation_file), job)
        except (ValueError, JobsFileError) as exc:
            return f"Not added: {exc}."
        return (
            f"Added job {job.name}: {job.at:%H:%M} New York, {days_words(job.days)}. Stop and "
            "start the signal loop on Activity so it picks it up."
        )

    from ..surfaces.kits_ui import KitPanel
    from .kits import checklist, chosen_kit, kits, use_kit

    kit_panel = KitPanel(
        lambda: list(kits().values()),
        chosen_kit,
        checklist,
        # the UI keeps the account it started with; the kit's applies after a restart
        use=None if hosted() else (lambda name: use_kit(name, set_env=False)),
    )

    market_panel = MarketPanel(
        plugin_host,
        lambda: [r for r in (args.broker, args.data) if r],
        # a hosted customer's desk is the operator's to change (`opentrader-hosted exec`)
        switch=None if hosted() else switch,
        add_automation=None if hosted() else add_automation,
    )

    strategies = Strategies(strategy, lambda: strategy_cards(journal, args.broker))
    strategy_pages = strategy_panel(args.broker, hosted(), journal_path)

    return WebApp(
        journal,
        snapshot=lambda: ui_snapshot(args, desk_connectors, journal),
        broker_mode=desk_connectors.mode,
        place=tap_placer(args, journal, inbox),
        change=ticket_changer(args, journal, inbox),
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
        teams=sorted(teams.teams),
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
        market=market_panel,
        kits=kit_panel,
        strategies=strategies,
        strategy_pages=strategy_pages,
        remote=remote,
    )


# each strategy's inbox, kept: it reads only what's new. Kept with the journal it reads, so a
# UI rebuilt for another strategy (with its own journal; the old one is closed) gets new ones.
_INBOXES: dict[tuple[str, str], tuple[Journal, Inbox]] = {}


def strategy_panel(broker: str | None, is_hosted: bool, journal_path: str = "") -> StrategyPanel:
    """The strategy page and New strategy, on the same commands as `opentrader strategy`. A
    hosted desk shows its strategies but doesn't make, archive or edit them."""
    from ..core.ports import Port
    from ..governance.live import LiveAccounts, paper_only
    from ..playbooks.loader import PlaybookError
    from ..playbooks.rules import read_form, save_rules
    from ..surfaces.strategy_ui import LiveCheck, RealMoney, StrategyPanel
    from .kits import checklist, kits
    from .strategies import (
        archive_strategy,
        automation_file,
        live_off,
        make_strategy,
        set_account,
        strategy_info,
        summary,
    )

    def accounts() -> list[str]:
        found = [DEFAULT_BROKER]
        if broker and not is_live_ref(broker):
            found.append(broker)
        for name in strategy_names():
            ref = summary(name)["broker"]
            if not is_live_ref(ref):
                found.append(ref)
        return list(dict.fromkeys(found))

    def create(name: str, template: str | None, copy: str | None, account: str | None) -> list[str]:
        return make_strategy(name, template, copy, account, journal_path)

    def playbook(name: str) -> Any:
        try:
            return library().get_playbook(name)
        except PlaybookError:
            return None

    def rules(name: str, form: Mapping[str, str]) -> str:
        book = library().get_playbook(name)
        description, persona, risk = read_form(form)
        save_rules(book, description, persona, risk, home())
        return (
            f"Saved your copy of the {name} rules. New chats and signals use them; an open "
            "chat keeps the old ones until New chat."
        )

    def save_filter(name: str, form: Mapping[str, str]) -> str:
        from ..triggers.filters import filter_from_form
        from ..triggers.jobsfile import JobsFileError, set_filter

        criteria = filter_from_form(form)
        try:
            set_filter(automation_file(name), criteria)
        except JobsFileError as exc:
            raise ValueError(str(exc)) from None
        if criteria.empty:
            return "Saved: every idea reaches the agent, as your sources send them."
        return (
            f"Saved: {'; '.join(criteria.describe())}. Ideas from now on are checked against "
            "it; the ones it leaves out show as Skipped in Signals."
        )

    def add_scan(name: str, form: Mapping[str, str]) -> str:
        from ..triggers.jobsfile import JobsFileError
        from ..triggers.jobsfile import add_scan as write_scan
        from ..triggers.scans import scan_from_form

        scan = scan_from_form(form)
        try:
            write_scan(automation_file(name), scan)
        except JobsFileError as exc:
            raise ValueError(str(exc)) from None
        return (
            f"Added the {scan.name} scan: {scan.describe()}. Each idea it finds shows in "
            "Signals and goes to the agent; nothing is placed without you."
        )

    def remove_scan(name: str, scan: str) -> str:
        from ..triggers.jobsfile import JobsFileError
        from ..triggers.jobsfile import remove_scan as drop_scan

        try:
            gone = drop_scan(automation_file(name), scan)
        except JobsFileError as exc:
            raise ValueError(str(exc)) from None
        return f"Took out the {scan} scan." if gone else f"There's no {scan} scan."

    def add_news(name: str, form: Mapping[str, str]) -> str:
        from ..triggers.jobsfile import JobsFileError
        from ..triggers.jobsfile import add_news as write_news
        from ..triggers.news import news_from_form

        feed = news_from_form(form)
        try:
            write_news(automation_file(name), feed)
        except JobsFileError as exc:
            raise ValueError(str(exc)) from None
        return (
            f"Added the {feed.name} news feed: {feed.describe()}. Each headline about your "
            "symbols shows in Signals and goes to the agent to judge."
        )

    def remove_news(name: str, feed: str) -> str:
        from ..triggers.jobsfile import JobsFileError
        from ..triggers.jobsfile import remove_news as drop_news

        try:
            gone = drop_news(automation_file(name), feed)
        except JobsFileError as exc:
            raise ValueError(str(exc)) from None
        return f"Took out the {feed} news feed." if gone else f"There's no {feed} news feed."

    def real_money(name: str) -> RealMoney:
        ref = summary(name)["broker"]
        flag = broker if broker and name == strategy() and broker != ref else ""
        if not is_live_ref(ref) or not journal_path:
            return RealMoney(ref, is_live_ref(ref), flag=flag)
        found = LiveAccounts(Journal(journal_path, strategy=name)).get(ref, name)
        if found is None:
            return RealMoney(ref, True, flag=flag)
        caps = f"orders up to ${found.max_order_notional:,.2f}, {found.max_orders_per_day} a day"
        return RealMoney(ref, True, True, caps, f"{found.enabled_at:%Y-%m-%d %H:%M} UTC", flag)

    def account_choices() -> list[str]:
        found = list(accounts())
        for d in connector_registry().descriptors():
            if Port.BROKER in d.ports and d.id != "paper":
                found += [f"{d.id}:{mode}" for mode in ("paper", "live") if mode in d.modes]
        return list(dict.fromkeys(found))

    def move(name: str, ref: str) -> list[str]:
        return set_account(name, ref, journal_path)

    def live_check(name: str) -> LiveCheck:
        ref = summary(name)["broker"]
        if not is_live_ref(ref):
            raise ValueError(f"{ref} is a paper account; move this strategy to a real one first")
        if paper_only():
            raise ValueError("this opentrader is paper-only")
        try:
            opened = _open(connector_registry(), ref, {})
            account = opened.account()
        except Exception as exc:  # noqa: BLE001 - said on the page
            raise ValueError(f"couldn't open {ref}: {type(exc).__name__}: {exc}") from None
        if getattr(opened, "mode", "paper") != "live":
            raise ValueError(f"{ref} opened a paper account; there's nothing to turn on")
        number = account.account_number or "live"
        return LiveCheck(ref, number, f"${account.equity:,.2f}", f"${account.cash:,.2f}")

    def go_live(name: str, max_order: str, per_day: str, typed: str) -> str:
        if not journal_path:
            raise ValueError("real money is turned on in the journal, which is off")
        try:
            cap = Decimal(max_order.strip().lstrip("$").replace(",", ""))
            count = int(per_day.strip())
        except (InvalidOperation, ValueError):
            raise ValueError("the caps must be numbers") from None
        if not cap.is_finite():
            raise ValueError("the caps must be numbers")
        check = live_check(name)  # the broker's word now, not what the page showed
        if typed.strip() != check.number:
            raise ValueError(f"type {check.number} exactly to turn it on")
        found = LiveAccounts(Journal(journal_path, strategy=name)).enable(
            check.account,
            None if check.number == "live" else check.number,
            cap,
            count,
            by="web:local",
            strategy=name,
        )
        return (
            f"Real money is on for {StrategyCard(name, '').title} on {check.account}: "
            f"orders up to ${found.max_order_notional:,.2f}, {found.max_orders_per_day} a day. "
            "Every order asks you first."
        )

    def stop_live(name: str) -> str:
        refs = live_off(name, journal_path)
        title = StrategyCard(name, "").title
        if not refs:
            return f"Real money was already off for {title}."
        return f"Real money is off for {title}; its orders on {', '.join(refs)} are blocked."

    return StrategyPanel(
        strategy_info,
        accounts,
        create=None if is_hosted else create,
        archive=None if is_hosted else (lambda name: archive_strategy(name, journal_path)),
        save_rules=None if is_hosted else rules,
        save_filter=None if is_hosted else save_filter,
        add_scan=None if is_hosted else add_scan,
        remove_scan=None if is_hosted else remove_scan,
        add_news=None if is_hosted else add_news,
        remove_news=None if is_hosted else remove_news,
        playbook=playbook,
        templates=lambda: list(kits().values()),
        checklist=checklist,
        real_money=real_money,
        set_account=None if is_hosted else move,
        account_choices=account_choices,
        live_check=None if is_hosted else live_check,
        go_live=None if is_hosted else go_live,
        stop_live=stop_live,
    )


def strategy_cards(journal: Journal, broker: str | None) -> list[StrategyCard]:
    """Every strategy for the switcher: its account and what waits in its inbox. The one
    this UI shows uses the account it opened."""
    from .strategies import summary

    now = datetime.now(UTC)
    current = strategy()
    cards = []
    for name in strategy_names():
        account = (broker if name == current and broker else None) or summary(name)["broker"]
        key = (journal.path, name)
        kept = _INBOXES.get(key)
        if kept is None or kept[0] is not journal:
            kept = _INBOXES[key] = (journal, Inbox(journal.view(name)))
        inbox = kept[1]
        waiting = len(inbox.pending(now))
        cards.append(StrategyCard(name, account, is_live_ref(account), waiting))
    return cards


def ui_remote(args: argparse.Namespace) -> tuple[Any, Any, list[str]]:
    """Remote mode's sign-in and TLS for `opentrader ui`, from its flags: (RemoteAuth or
    None on 127.0.0.1, an SSLContext or None, and every reason it may not start)."""
    import ssl

    from ..surfaces.remote import RemoteAuth
    from ..surfaces.web import tls_context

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
    from ..surfaces.remote import login_status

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
    from ..surfaces.remote import (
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
    from ..surfaces import remote as r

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

    from ..surfaces import remote as r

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
    from ..surfaces.web import WebServer, login_key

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
    # so the loop's ticket alerts can link to this UI's inbox (never with the key)
    loop_env = {UI_PORT_ENV: str(server.port)}
    if remote is not None:
        loop_env[UI_URL_ENV] = remote.plan.url(server.port)
    if app.runner is not None:
        app.runner.env = {**(app.runner.env or {}), **loop_env}
        app.runner.start()
        print("signal loop started: signals become inbox tickets (see Activity in the UI)")
    raw = getattr(args, "raw_argv", None)
    if raw is not None and app.strategies is not None:
        switch = strategy_switcher(server, raw, journal_path, remote, loop_env)
        app.strategies.switch = switch
        app.strategies.reload = lambda: switch(strategy(), again=True)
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
        if server.app.runner is not None:
            server.app.runner.stop()
        server.stop()


def strategy_switcher(
    server: Any, raw: list[str], journal_path: str, remote: Any, loop_env: dict[str, str]
) -> Callable[..., str | None]:
    """Switching the UI to another strategy: its settings fill this process's defaults, the
    UI is built again for it (its account, playbook, plugins, chats and signal loop), and the
    server serves that from the next request. The tab, the sign-in and the key stay. Flags
    `opentrader ui` was started with still apply. Returns None, or why it didn't switch, in
    which case the UI stays as it was."""
    from ..firstrun import FILLED, SETTING_ENV, apply_settings
    from ..plugins.desk import DeskFileError, read_desk
    from .parser import build_parser
    from .strategies import use_strategy

    lock = threading.Lock()

    def switch(name: str, again: bool = False) -> str | None:
        with lock:
            if name not in strategy_names():
                return f"there is no strategy {name!r}"
            old = server.app
            before = strategy()
            if name == before and not again:
                return None
            try:  # its own files, before anything changes: a broken one keeps the UI here
                read_desk(strategy_home(name))
            except DeskFileError as exc:
                return str(exc)
            saved = {var: os.environ.get(var) for var in (STRATEGY_ENV, *SETTING_ENV.values())}
            filled = dict(FILLED)

            def put_back() -> None:
                for var, value in saved.items():
                    if value is None:
                        os.environ.pop(var, None)
                    else:
                        os.environ[var] = value
                FILLED.clear()
                FILLED.update(filled)

            for var in SETTING_ENV.values():  # the last strategy's defaults, not yours
                if var in FILLED and os.environ.get(var) == FILLED[var]:
                    os.environ.pop(var)
                    FILLED.pop(var)
            os.environ[STRATEGY_ENV] = name
            try:
                apply_settings()
                args = build_parser().parse_args(raw)
                args.raw_argv = raw
                new = build_ui(args, journal_path, remote)
            except Exception as exc:  # a broken settings file, say: stay where we were
                put_back()
                return f"{type(exc).__name__}: {exc}"
            new.key, new.port = old.key, old.port
            if remote is not None:  # sign-ins are recorded in the open journal
                remote.record = new.journal.record
            new.strategies.switch = old.strategies.switch
            new.strategies.reload = old.strategies.reload
            if old.runner is not None:
                old.runner.stop()
            server.app = new
            if new.runner is not None:
                new.runner.env = {**(new.runner.env or {}), **loop_env}
                new.runner.start()
            # the next `opentrader` command, and the next `opentrader ui`, start here too
            with contextlib.redirect_stdout(io.StringIO()):
                use_strategy(name)
            # pages still being served by the old app finish first
            threading.Timer(30, old.journal.close).start()
            return None

    return switch
