"""Alerts to every destination in automation.toml's `[[notify]]`: tickets waiting, fills,
stops and targets that filled, failures, halts and the daily loss limit.

`opentrader run` hands each pass to an `Outbox`. It reads what is new in the journal (fills,
risk checks, failed signals and jobs), the inbox's pending tickets and the HALT file, turns
each into a notification and sends it to the destinations whose `alerts` ask for that kind.
Telegram's tickets, with their buttons, stay with `Approvals`; nothing sent from here has a
button, so a ticket alert says where to approve it instead.

Every send lands in the journal (`notify_sent`, `notify_failed`) with its kind and a key for
what it was about, so a restart doesn't send a ticket again. A destination gets at most
`per_minute` messages a minute: past that, what is waiting goes out as one message listing
it all. A failed send is tried again on the next passes, up to SEND_TRIES times, and never
raises: a chat app being down must not stop the run or an order.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from ..core.ports import Notification, Notifier
from ..governance.calendar import MARKET_TZ, MarketCalendar
from ..governance.live import is_live_ref
from ..journal import Journal, JournalEvent
from .config import ALERT_KINDS, Notify
from .inbox import Inbox
from .notify import ticket_alert

PER_MINUTE = 6  # messages a destination gets in a minute; more wait and go out as one
SEND_TRIES = 3
DIGEST_LINES = 12  # alerts listed one by one in a combined message
ERROR_CHARS = 200
WINDOW = timedelta(minutes=1)
_WATCHED = ("fill", "risk_check", "signal_handled", "job_run")


@dataclass(frozen=True)
class Alert:
    kind: str  # one of ALERT_KINDS, or "test"
    key: str  # what it is about (a ticket, an order...), so it is sent once
    notification: Notification
    ticket_id: str | None = None


@dataclass
class _Waiting:
    alert: Alert
    tries: int = 0


@dataclass
class Destination:
    notify: Notify
    notifier: Notifier
    waiting: list[_Waiting] = field(default_factory=list)
    recent: deque[datetime] = field(default_factory=deque)  # sends in the last minute

    @property
    def ref(self) -> str:
        return self.notify.ref


def safe_error(text: str) -> str:
    """An error as it may be shown or journaled: keys and tokens hidden, kept short."""
    from ..surfaces.chat import redact  # imported here: surfaces import the triggers

    flat = " ".join(redact(str(text)).split())
    return flat if len(flat) <= ERROR_CHARS else flat[: ERROR_CHARS - 1] + "…"


def send_safely(notifier: Notifier, notification: Notification) -> str | None:
    """Send; the error in words (redacted) when it didn't go, else None. Never raises."""
    try:
        result = notifier.send(notification)
    except Exception as exc:
        return safe_error(f"{type(exc).__name__}: {exc}")
    return None if result.ok else safe_error(result.error or "not sent")


class Outbox:
    def __init__(
        self,
        journal: Journal,
        inbox: Inbox,
        destinations: Sequence[tuple[Notify, Notifier]],
        *,
        clock: Callable[[], datetime],
        halt_path: Path | None = None,
        ui_url: str | None = None,
        per_minute: int = PER_MINUTE,
    ) -> None:
        self.journal = journal
        self.inbox = inbox
        self.destinations = [Destination(n, notifier) for n, notifier in destinations]
        self.ui_url = ui_url
        self.per_minute = max(per_minute, 1)
        self._clock = clock
        self._halt_path = halt_path
        # what the HALT file said last pass; the first pass only notes it
        self._halted = halt_path.exists() if halt_path is not None else None
        # from now on: a restart doesn't replay old fills, only tickets still pending
        self._cursor = journal.last_id()
        self._failing: dict[str, str] = {}  # signal sources failing now, by ref: the alert key
        self._extra: list[Alert] = []  # alerts from the run loop itself (see `saw`)
        self._count = 0
        self._done: set[tuple[str, str, str]] = set()  # (ref, kind, key) sent or given up on
        tries: dict[tuple[str, str, str], int] = {}
        for e in journal.events(kind="notify_sent"):
            self._done.add(_done_key(e))
        for e in journal.events(kind="notify_failed"):
            key = _done_key(e)
            tries[key] = tries.get(key, 0) + 1
            if tries[key] >= SEND_TRIES:
                self._done.add(key)

    def _stamp(self) -> str:
        """A key for something that can happen again (a halt, a source failing): the time,
        and a count so two in one second stay apart."""
        self._count += 1
        return f"{self._clock():%Y%m%d%H%M%S}.{self._count}"

    # -- what to say -------------------------------------------------------------------

    def collect(self) -> list[Alert]:
        """Everything new since the last pass, as alerts (not yet sent)."""
        now = self._clock()
        alerts = [
            Alert("tickets", item.ticket_id, ticket_alert(item, self.ui_url), item.ticket_id)
            for item in self.inbox.pending(now)
        ]
        events = self.journal.events(after=self._cursor)
        if events:
            self._cursor = events[-1].id
        for e in events:
            if e.kind in _WATCHED:
                alerts += self._from_event(e)
        if self._halt_path is not None:
            halted = self._halt_path.exists()
            if self._halted is not None and halted != self._halted:
                alerts.append(_halt_alert(halted, self._stamp()))
            self._halted = halted
        alerts += self._extra
        self._extra = []
        return alerts

    def saw(self, outcomes: Sequence[Any]) -> None:
        """The run loop's outcomes for one pass: a chat source that can't be read is a
        failure, alerted once until it reads again."""
        failing = {
            o.origin.removeprefix("source:"): o.error
            for o in outcomes
            if o.origin.startswith("source:") and o.error
        }
        for ref in list(self._failing):
            if ref not in failing:
                del self._failing[ref]  # it reads again; a new failure alerts again
        for ref, error in failing.items():
            if ref in self._failing:
                continue
            key = f"source:{ref}:{self._stamp()}"
            self._failing[ref] = key
            self._extra.append(
                Alert(
                    "failures",
                    key,
                    Notification(
                        f"Can't read {ref}",
                        f"The signal loop can't read trade calls from {ref}: "
                        f"{safe_error(error)}. It keeps trying; you'll hear when it fails "
                        "again after reading.",
                        "warning",
                    ),
                )
            )

    def loop_failed(self, error: str) -> list[str]:
        """The signal loop itself stopped: tell everyone who gets failures, now."""
        note = Notification(
            "The signal loop stopped",
            f"`opentrader run` stopped on an error: {safe_error(error)}. No signals are "
            "handled and no alerts sent until it is started again.",
            "warning",
        )
        alert = Alert("failures", f"loop:{self._stamp()}", note)
        lines = []
        for dest in self.destinations:
            if "failures" in dest.notify.alerts:
                lines.append(self._deliver(dest, [alert]))
        return lines

    def _from_event(self, e: JournalEvent) -> list[Alert]:
        p = e.payload
        if e.kind == "fill":
            return self._fill(e)
        if e.kind == "risk_check" and not p.get("passed", True):
            for check in p.get("checks") or ():
                if check.get("name") == "daily_loss" and not check.get("passed", True):
                    day = e.ts.astimezone(MARKET_TZ).date()
                    account = e.account_ref or "?"
                    return [
                        Alert(
                            "loss_limit",
                            f"{account}:{day}",
                            Notification(
                                f"Daily loss limit hit on {account}",
                                f"{check.get('detail') or 'The daily loss limit was reached.'} "
                                "New buys are blocked for the rest of the day; sells and "
                                "closes still go through. `opentrader risk` shows the limit.",
                                "warning",
                            ),
                        )
                    ]
            return []
        if e.kind == "signal_handled" and p.get("failed"):
            sid = str(p.get("signal_id", "?"))
            return [
                Alert(
                    "failures",
                    f"signal:{sid}",
                    Notification(
                        f"Signal {sid} failed",
                        f"The agent couldn't handle signal {sid}, even after trying again: "
                        f"{safe_error(p.get('outcome') or 'no reason given')}. Retry it from "
                        "Signals in the web UI.",
                        "warning",
                    ),
                )
            ]
        if e.kind == "job_run" and p.get("error"):
            job = str(p.get("job", "?"))
            day = e.ts.astimezone(MARKET_TZ).date()
            return [  # once a day: a failed job is tried again a few times
                Alert(
                    "failures",
                    f"job:{job}:{day}",
                    Notification(
                        f"Job {job} failed",
                        f"The scheduled job {job} failed: {safe_error(p['error'])}. It is "
                        "tried again while its start window lasts.",
                        "warning",
                    ),
                )
            ]
        return []

    def _fill(self, e: JournalEvent) -> list[Alert]:
        orders = self.journal.events(kind="order", order_id=e.order_id, newest_first=True, limit=1)
        order = orders[0].payload.get("order", {}) if orders else {}
        intent = order.get("intent") or {}
        symbol = (intent.get("instrument") or {}).get("symbol", "?")
        side = "Bought" if intent.get("side") == "buy" else "Sold"
        qty = e.payload.get("quantity", "?")
        price = e.payload.get("price", "?")
        account = e.account_ref or intent.get("account_ref") or ""
        money = " Real money (live account)." if is_live_ref(account) else ""
        exit_kind = _exit_kind(order)
        what = f"{side} {_number(qty)} {symbol} at {_number(price)}"
        if exit_kind is not None:
            return [
                Alert(
                    "exits",
                    str(e.order_id),
                    Notification(
                        f"{exit_kind.capitalize()} filled: {symbol}",
                        f"{what}, the position's {exit_kind}.{money}",
                        "warning",
                    ),
                    e.ticket_id,
                )
            ]
        return [
            Alert(
                "fills",
                str(e.order_id),
                Notification(f"Filled: {symbol}", f"{what}.{money}"),
                e.ticket_id,
            )
        ]

    # -- sending -----------------------------------------------------------------------

    def run_once(self) -> list[str]:
        """Collect what is new, queue it for the destinations that want it, and send what
        each destination's limit allows. Returns lines for the terminal."""
        alerts = self.collect()
        for dest in self.destinations:
            queued = {(w.alert.kind, w.alert.key) for w in dest.waiting}
            for alert in alerts:
                done = (dest.ref, alert.kind, alert.key)
                if alert.kind not in dest.notify.alerts or done in self._done:
                    continue
                if alert.kind == "tickets" and dest.notify.takes_taps:
                    continue  # Approvals sends Telegram's, with the buttons
                if (alert.kind, alert.key) not in queued:
                    dest.waiting.append(_Waiting(alert))
                    queued.add((alert.kind, alert.key))
        lines = []
        for dest in self.destinations:
            lines += self._flush(dest)
        return lines

    def _flush(self, dest: Destination) -> list[str]:
        now = self._clock()
        # a ticket answered or expired while it waited needn't be sent any more
        dest.waiting = [w for w in dest.waiting if self._still_news(w.alert, now)]
        while dest.recent and now - dest.recent[0] >= WINDOW:
            dest.recent.popleft()
        room = self.per_minute - len(dest.recent)
        if not dest.waiting or room <= 0:
            return []
        if len(dest.waiting) <= room:
            batches = [[w] for w in dest.waiting]
        else:  # the rest go as one message, so a burst of fills is one ping, not twenty
            batches = [[w] for w in dest.waiting[: room - 1]] + [dest.waiting[room - 1 :]]
        lines = []
        for batch in batches:
            lines.append(self._deliver(dest, [w.alert for w in batch], batch))
        return lines

    def _still_news(self, alert: Alert, now: datetime) -> bool:
        if alert.kind != "tickets" or alert.ticket_id is None:
            return True
        item = self.inbox.get(alert.ticket_id, now)
        return item is not None and item.status == "pending"

    def _deliver(
        self, dest: Destination, alerts: list[Alert], waiting: list[_Waiting] | None = None
    ) -> str:
        note = alerts[0].notification if len(alerts) == 1 else self._digest(alerts)
        dest.recent.append(self._clock())
        error = send_safely(dest.notifier, note)
        for i, alert in enumerate(alerts):
            payload = {"kind": alert.kind, "ref": dest.ref, "key": alert.key}
            payload["title"] = alert.notification.title[:80]
            if len(alerts) > 1:
                payload["combined"] = len(alerts)
            if error is None:
                self.journal.record("notify_sent", payload, ticket_id=alert.ticket_id)
                self._done.add((dest.ref, alert.kind, alert.key))
            else:
                tries = 1
                if waiting is not None:
                    waiting[i].tries += 1
                    tries = waiting[i].tries
                payload |= {"error": error, "tries": tries}
                self.journal.record("notify_failed", payload, ticket_id=alert.ticket_id)
                if tries >= SEND_TRIES or waiting is None:
                    self._done.add((dest.ref, alert.kind, alert.key))
        if waiting is not None:
            sent_or_dropped = {id(w) for w in waiting if error is None or w.tries >= SEND_TRIES}
            dest.waiting = [w for w in dest.waiting if id(w) not in sent_or_dropped]
        what = alerts[0].notification.title if len(alerts) == 1 else f"{len(alerts)} alerts"
        if error is None:
            return f"{dest.ref}: sent {what}"
        later = ""
        if waiting is not None:
            gave_up = max(w.tries for w in waiting) >= SEND_TRIES
            later = "; giving up" if gave_up else "; will try again"
        return f"{dest.ref}: couldn't send {what}: {error}{later}"

    def _digest(self, alerts: list[Alert]) -> Notification:
        lines = []
        for alert in alerts[:DIGEST_LINES]:
            first = alert.notification.body.split("\n", 1)[0]
            lines.append(f"- {alert.notification.title}: {first}")
        if len(alerts) > DIGEST_LINES:
            more = len(alerts) - DIGEST_LINES
            lines.append(f"- and {more} more; `opentrader journal` lists them all")
        tickets = [a for a in alerts if a.kind == "tickets"]
        link = None
        if tickets:
            where = f"the web UI inbox ({self.ui_url})" if self.ui_url else "the web UI inbox"
            lines.append(f"\nApprove or decline tickets in {where}, or with `opentrader inbox`.")
            link = self.ui_url
            if any("live" in a.notification.title for a in tickets):
                lines.append(
                    "Live tickets (real money) need approval in the terminal or in the web UI "
                    "with the Real money box ticked."
                )
        return Notification(f"{len(alerts)} alerts", "\n".join(lines), "info", link=link)

    # -- briefs ------------------------------------------------------------------------

    def briefs(self, calendar: MarketCalendar, build: Callable[[], Notification]) -> list[str]:
        """The morning brief to each destination whose time it is, built once. A failed send
        is tried again on later passes while the start window lasts, 3 times."""
        now = self._clock()
        due = []
        for dest in self.destinations:
            brief = dest.notify.brief
            if brief is None:
                continue
            sent = [e for e in self.journal.events(kind="brief_sent") if _ref(e) == dest.ref]
            if not brief.due(now, sent[-1].ts if sent else None, calendar):
                continue
            since = brief.scheduled_for(now, calendar)
            failed = self.journal.events(kind="brief_failed", since=since)
            if sum(1 for e in failed if _ref(e) == dest.ref) >= SEND_TRIES:
                continue
            due.append(dest)
        if not due:
            return []
        try:
            note: Notification | None = build()
            build_error = None
        except Exception as exc:
            note, build_error = None, safe_error(f"{type(exc).__name__}: {exc}")
        lines = []
        for dest in due:
            error = build_error or send_safely(dest.notifier, note)  # type: ignore[arg-type]
            if error is None:
                dest.recent.append(now)
            self.journal.record(
                "brief_failed" if error else "brief_sent", {"ref": dest.ref, "error": error}
            )
            said = f"couldn't send, {error}" if error else "sent"
            lines.append(f"morning brief to {dest.ref}: {said}")
        return lines


def _ref(e: JournalEvent) -> str | None:
    return e.payload.get("ref")


def _done_key(e: JournalEvent) -> tuple[str, str, str]:
    p = e.payload
    return (str(p.get("ref")), str(p.get("kind")), str(p.get("key")))


def _number(value: Any) -> str:
    text = str(value)
    return text.rstrip("0").rstrip(".") if "." in text and "e" not in text.lower() else text


def _exit_kind(order: dict[str, Any]) -> str | None:
    """ "stop-loss" or "take-profit" when the order closes a position at its exit price: a
    bracket's leg, or a stop or target the user set on the web UI. None for other orders."""
    intent = order.get("intent") or {}
    if intent.get("side") != "sell":
        return None
    stop = intent.get("order_type") in ("stop", "stop_limit")
    if order.get("parent_id"):
        return "stop-loss" if stop else "take-profit"
    if stop:
        return "stop-loss"
    if str(intent.get("rationale") or "").startswith(("Added the target", "Changed the target")):
        return "take-profit"
    return None


def _halt_alert(halted: bool, stamp: str) -> Alert:
    if halted:
        note = Notification(
            "Trading halted",
            "The kill switch is on: every new order is blocked until `opentrader resume` "
            "(or Resume in the web UI).",
            "warning",
        )
    else:
        note = Notification(
            "Trading resumed",
            "The kill switch is off: new orders go through again, each still checked "
            "against the risk limits.",
        )
    return Alert("halts", f"{'halted' if halted else 'resumed'}:{stamp}", note)


def describe_alerts(kinds: Collection[str]) -> str:
    """A destination's alerts in words, for `opentrader notify list` and the web UI."""
    if not kinds:
        return "no alerts"
    return "; ".join(ALERT_KINDS[k] for k in ALERT_KINDS if k in kinds)
