"""`jobs`, `alerts`, `brief`, `notify`, `chats` and `parse`: the loop's inputs and outputs."""

from __future__ import annotations

import argparse
import errno
import json
import os
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..connectors import (
    ConnectorError,
)
from ..core.options import describe_contract, resolve_instrument
from ..core.ports import Notifier
from ..governance import (
    MarketCalendar,
)
from ..journal import Journal
from ..triggers import (
    Alerts,
    Automation,
    AutomationConfig,
    Inbox,
    WebhookServer,
    message_template,
    morning_brief,
    parse_call,
)
from ..triggers.alerts import describe_alerts, destination_id, safe_error, send_safely
from ..triggers.config import ALERT_KINDS, Notify, days_words
from ..triggers.tradingview import WEBHOOK_PATH
from .common import (
    _load_automation,
    _need_journal,
    _open,
    _path,
    _stamp,
    connector_registry,
    halt_path,
    open_connectors,
    ui_inbox_url,
)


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
    if s.signal_team:
        print(f"  signals are handled by the {s.signal_team} team; its tickets wait in the inbox")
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
        if job.watchlist:
            playbook += f", {job.watchlist} watchlist"
        if job.plugin:
            playbook += f", from {job.plugin}'s {job.automation or 'automation'}"
        print(f"  {job.name}: {job.at:%H:%M} New York, {days_words(job.days)}{playbook}{ran}")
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
        print(
            f"  {a.name}: {symbols}, for the {a.strategy} strategy, added "
            f"{a.created_at.astimezone():%Y-%m-%d}{note}"
        )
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
    print(
        f"alert {args.name} added for the {journal.strategy} strategy. Its secret is shown "
        "only now; keep it out of chats.\n"
    )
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
        account_ref=args.broker,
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
    from ..core.ports import Notification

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
