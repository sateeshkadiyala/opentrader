"""`inbox`, `signal` and `run`: tickets that wait for you, and the signal loop."""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time as clock
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from ..core.models import OrderIntent, Side
from ..core.options import describe_contract
from ..core.paths import MAIN, STRATEGY_ENV, strategy, strategy_names
from ..core.spreads import describe_intent, describe_legs, limit_words, risk_words
from ..governance import (
    MarketCalendar,
    OrderGate,
    ProposalResult,
    RiskLimits,
    Ticket,
    stops_waiting,
)
from ..journal import Journal
from ..runtime.engine import (
    ToolRun,
)
from ..teams import Consult
from ..triggers import (
    Agent,
    Approvals,
    Automation,
    AutomationConfig,
    Inbox,
    InboxItem,
    SignalQueue,
    manual_signal,
    refused_kind,
)
from ..triggers.alerts import Outbox, safe_error
from ..triggers.config import ALERT_KINDS
from ..triggers.filters import SignalFilter
from ..triggers.news import News
from ..triggers.notify import ChangeTicket, PlaceTicket, drifted
from ..triggers.scans import Scan
from ..triggers.signals import signal_instrument
from .alerts import build_brief, open_destinations, open_feeds, start_webhook
from .common import (
    SetupError,
    _load_automation,
    _need_journal,
    _path,
    _stamp,
    ask_ticket,
    desk_jobs,
    desk_news,
    desk_scans,
    format_ticket,
    halt_path,
    open_connectors,
    ui_inbox_url,
)
from .desk import build_desk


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
    where += f", {item.team} team" if item.team else ""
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
    gate.team = item.team  # the placed order's results count for the team that proposed it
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
    sending = []

    def guarded(ticket: Ticket) -> bool:
        if not approve(ticket):
            return False
        if not inbox.holds(item.ticket_id, claim):
            lost.append("the ticket expired or was handled elsewhere while waiting")
            return False
        inbox.sending(item.ticket_id)
        sending.append(True)
        return True

    gate.approver = guarded
    gate.approved_by = by
    gate.inbox_ticket = item.ticket_id
    try:
        # the verdict the ticket showed, used again while it's fresh: the user saw that one
        result = gate.propose(item.intent, reviewed=item.review)
    except BaseException:
        # once sending, only a failure the broker confirmed (no order there) frees the ticket:
        # anything else (a lost answer, a journal error after it went out, an interrupt) may
        # have left the order live
        if not sending or gate.refused:
            inbox.release(item.ticket_id)
        raise
    finally:
        gate.inbox_ticket = None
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


def ticket_changer(args: argparse.Namespace, journal: Journal, inbox: Inbox) -> ChangeTicket:
    """What Change does to a ticket: the changed order goes through every check again (and
    the reviewer, when it is on) and waits as a new ticket, until the old one's expiry; the
    old one is closed as changed. Nothing is placed: the user approves the new ticket."""

    def change(item: InboxItem, intent: OrderIntent, by: str) -> str:
        try:
            gate = _inbox_gate(args, journal, item)
        except SetupError as exc:
            return f"Not changed: {exc}."
        if inbox.claim(item.ticket_id, by) is None:
            return "Nothing done: it is being placed or rejected elsewhere."
        gate.approver = None
        gate.queue = lambda ticket: inbox.add(ticket, expires_at=item.expires_at)
        try:
            result = gate.propose(intent)
        except Exception as exc:  # the broker is down, say: the ticket waits as it was
            inbox.release(item.ticket_id)
            return f"Not changed, {type(exc).__name__}: {exc}. The ticket waits as it was."
        if result.outcome != "queued":
            inbox.release(item.ticket_id)
            return f"Not changed, {result.message}. The ticket waits as it was."
        inbox.resolve(item.ticket_id, "changed", by, f"changed to {result.ticket_id}")
        return (
            f"Changed: the new order passed every check and waits as ticket {result.ticket_id}. "
            "Approve it when it looks right."
        )

    return change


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


def run_lock(journal_path: str) -> Any:
    """Hold the lock that lets one signal loop work a strategy's part of a journal at a
    time, so two loops don't hand the same signal to the agent twice. Returns the open lock
    file, to keep open while the loop runs, or None when another loop holds it. Released
    when the process ends."""
    if journal_path in ("", ":memory:"):
        return True  # a journal no other process can see
    # one loop per strategy: main's lock keeps the name it always had
    name = strategy()
    path = Path(f"{journal_path}.run.lock" if name == MAIN else f"{journal_path}.run.{name}.lock")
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
        names = strategy_names()
        if os.environ.get(STRATEGY_ENV) or len(names) == 1:
            return _run_automation(args, journal_path)
        return run_every_strategy(names, getattr(args, "raw_argv", None) or [])
    finally:
        restore()


# flags that belong to one strategy, so they can't be given to all of them at once
ONE_STRATEGY_FLAGS = ("--config", "--broker", "--paper-state", "--data", "--data-dir")


def _run_words(raw: list[str]) -> list[str]:
    """What follows `run` in the command line."""
    skip = False
    for i, word in enumerate(raw):
        if skip:
            skip = False
        elif word == "--strategy":
            skip = True
        elif word == "run":
            return raw[i + 1 :]
    return []


def fresh_filter(path: Path, first: SignalFilter) -> Callable[[], SignalFilter]:
    """The [filter] as automation.toml says now, so a filter saved on the strategy page (or
    by hand) applies from the next signal without a restart. A file that stops reading
    keeps the last filter that read."""
    last = [first]
    stamp = [_stamp_of(path)]

    def criteria() -> SignalFilter:
        now = _stamp_of(path)
        if now != stamp[0]:
            stamp[0] = now
            try:
                last[0] = AutomationConfig.load(path).filter
            except (ValueError, OSError):
                pass
        return last[0]

    return criteria


def fresh_scans(path: Path, first: list[Scan]) -> Callable[[], list[Scan]]:
    """The scans, read again when automation.toml changes (the strategy page adds them while
    the loop runs). A file that doesn't read keeps the last good list."""
    return _fresh(path, first, lambda config: desk_scans(config))


def fresh_news(path: Path, first: list[News]) -> Callable[[], list[News]]:
    """The news feeds, read again when automation.toml changes, like the scans."""
    return _fresh(path, first, lambda config: desk_news(config))


def _fresh(path: Path, first: Any, read: Callable[[AutomationConfig], Any]) -> Callable[[], Any]:
    stamp = [_stamp_of(path)]
    last = [first]

    def current() -> Any:
        now = _stamp_of(path)
        if now != stamp[0]:
            stamp[0] = now
            try:
                last[0] = read(AutomationConfig.load(path))
            except (ValueError, OSError):
                pass
        return last[0]

    return current


def news_reader(broker: str | None) -> Callable[[News, datetime], list[Any]]:
    """Fetches a feed's latest items: Alpaca's through its connector (opened once, with your
    saved keys), RSS and the SEC over plain HTTPS."""
    from ..triggers.news import read_rss, read_sec
    from .common import _open, connector_registry

    opened: dict[str, Any] = {}

    def read(feed: News, since: datetime) -> list[Any]:
        if feed.kind == "rss":
            return read_rss(feed)
        if feed.kind == "sec":
            return read_sec(feed)
        ref = feed.account or (broker if broker and broker.startswith("alpaca:") else "")
        ref = ref or "alpaca:paper"
        if ref not in opened:
            opened[ref] = _open(connector_registry(), ref, {})
        adapter = opened[ref]
        if not hasattr(adapter, "news"):
            raise ValueError(f"{ref} doesn't serve news")
        return list(adapter.news(list(feed.symbols), since))

    return read


def _stamp_of(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return st.st_mtime_ns, st.st_size


def run_every_strategy(names: list[str], raw: list[str]) -> int:
    """`opentrader run` with more than one strategy and none picked: one loop for each, as
    its own process, as if `opentrader --strategy NAME run` were typed for every NAME. Their
    lines come out here, each with its strategy's name; Ctrl-C stops them all. A TradingView
    webhook (--webhook) is main's alone, since only one process can listen on its port."""
    import subprocess

    from ..firstrun import FILLED

    words = _run_words(raw)
    given = [f for f in ONE_STRATEGY_FLAGS for w in words if w == f or w.startswith(f + "=")]
    if given:
        print(
            f"error: {given[0]} sets one strategy's loop, and every strategy's would start; "
            "add --strategy NAME (`opentrader strategy list` shows them)",
            file=sys.stderr,
        )
        return 2
    others = list(words)
    for i, word in enumerate(others):  # main keeps the webhook
        if word == "--webhook":
            del others[i : i + 2]
            break
        if word.startswith("--webhook="):
            del others[i]
            break
    # the defaults this process took from its strategy's settings are not the others'
    env = {k: v for k, v in os.environ.items() if not (k in FILLED and v == FILLED[k])}
    width = max(len(n) for n in names)
    procs: list[tuple[str, subprocess.Popen[str]]] = []
    printing = threading.Lock()

    def relay(name: str, proc: subprocess.Popen[str]) -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            with printing:
                print(f"[{name:<{width}}] {line.rstrip()}", flush=True)

    readers = []
    try:
        for name in names:
            command = [sys.executable, "-m", "opentrader", "run"]
            command += words if name == MAIN else others
            proc = subprocess.Popen(
                command,
                env={**env, STRATEGY_ENV: name, "PYTHONUNBUFFERED": "1"},
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            procs.append((name, proc))
            reader = threading.Thread(target=relay, args=(name, proc), daemon=True)
            reader.start()
            readers.append(reader)
        print(f"opentrader run · {len(names)} strategies: {', '.join(names)}", flush=True)
        codes = []
        for name, proc in procs:
            code = proc.wait()
            codes.append(code)
            if code:
                with printing:
                    print(f"[{name:<{width}}] stopped (exit {code})", flush=True)
        for reader in readers:
            reader.join(5)
        return max(codes, default=0)
    except KeyboardInterrupt:  # each loop got Ctrl-C too, and stops on its own
        for _name, proc in procs:
            try:
                proc.wait(10)
            except subprocess.TimeoutExpired:
                proc.terminate()
        return 0
    finally:
        for _name, proc in procs:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(5)
                except subprocess.TimeoutExpired:
                    proc.kill()


def _run_automation(args: argparse.Namespace, journal_path: str | None) -> int:
    from ..surfaces.runner import watch_parent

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
    config = desk_jobs(config)  # skips jobs whose plugin is off, adds their watchlists
    scans = desk_scans(config)  # each with its watchlist's symbols
    news = desk_news(config)

    def daily_bars() -> Any:  # opened on the first scan, which may be added while it runs
        from .results import open_data

        return open_data(args.data, args.data_dir, args.broker)

    inbox = Inbox(journal, ttl=config.inbox_ttl)

    def make_agent(playbook: str | None, model: str | None, origin: str, budget: int) -> Agent:
        # [signals] team: a team handles each signal; its lead's tickets still only queue
        team = config.signal_team if origin.startswith("signal:") else None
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
            team_name=team,
        )
        if desk.gate is None:
            raise SetupError("no broker or market data; orders can't be proposed")
        stamp = _stamp()
        with_team = f" with the {team} team" if team else ""
        print(f"{stamp}  {origin}: asking {desk.model}{with_team}", flush=True)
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
        criteria=fresh_filter(path, config.filter),
        data=daily_bars,
        scans=fresh_scans(path, scans),
        news=fresh_news(path, news),
        read_news=news_reader(args.broker),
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
            account_ref=args.broker,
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
    for scan in scans:
        print(f"scan {scan.name}: {scan.describe()}")
    for feed in news:
        print(f"news {feed.name}: {feed.describe()}")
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
                elif outcome.origin.startswith("scan:"):
                    print(f"{stamp}  {outcome.origin}: {outcome.answer}")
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


SYNC_EVERY = 60.0  # seconds between order syncs, for fill alerts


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
