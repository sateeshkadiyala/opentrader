"""Unattended runs: hand each new signal, and each scheduled job when it is due, to an agent.

The agent runs with nobody at the terminal. It has the same tools and risk checks as a chat,
but its order gate puts every ticket in the inbox instead of asking, and no standing rule
applies, so nothing it proposes is placed until the user approves it. `make_agent` builds a
fresh agent for each run (fresh broker state, fresh history), so one run can't steer the next.

A signal that arrives once the monthly model usage cap is reached is skipped, not retried:
its record says why, and Signals in the web UI can retry it once the cap allows.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from ..core.models import AssetClass, NewsItem, Signal
from ..core.ports import MarketDataPort, SignalSource
from ..governance.calendar import MarketCalendar
from ..governance.tools import GATE_APPROVED
from ..journal import Journal, scoped
from ..runtime.engine import Engine, Session, TurnResult
from .chat import message_signal, parse_call
from .config import AutomationConfig, Job, Source
from .filters import SignalFilter
from .news import News, about, news_signal
from .scans import Scan, run_scan
from .signals import SignalQueue, signal_prompt

SIGNAL_TRIES = 3  # a run that fails (model down, broker unreachable) is retried on later passes


@dataclass
class Agent:
    engine: Engine
    session: Session


# (playbook, model, origin, token budget) -> an agent ready to run one prompt
AgentFactory = Callable[[str | None, str | None, str, int], Agent]


@dataclass(frozen=True)
class RunOutcome:
    origin: str  # signal:<id> or job:<name>
    tickets: tuple[str, ...]  # tickets the run put in the inbox
    answer: str
    error: str | None = None
    skipped: bool = False  # the usage cap refused the model call


class Automation:
    def __init__(
        self,
        journal: Journal,
        config: AutomationConfig,
        make_agent: AgentFactory,
        *,
        calendar: MarketCalendar | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        feeds: Sequence[tuple[Source, SignalSource]] = (),
        on_signal: Callable[[Signal], None] | None = None,
        asset_classes: frozenset[AssetClass] | None = None,
        criteria: Callable[[], SignalFilter] | None = None,
        data: MarketDataPort | Callable[[], MarketDataPort] | None = None,
        scans: Sequence[Scan] | Callable[[], Sequence[Scan]] | None = None,
        news: Sequence[News] | Callable[[], Sequence[News]] | None = None,
        read_news: Callable[[News, datetime], list[NewsItem]] | None = None,
    ) -> None:
        """`asset_classes` are risk.toml's, when known: a signal for any other kind of
        instrument is still handed to the agent, told that the risk checks refuse it.

        `scans` are the config's, with their watchlists' symbols added (the run command passes
        a callable that reads them again when the file changes); `data` is the feed they read
        daily bars from, or a callable that opens it on the first scan. `news` are the news
        feeds, likewise, and `read_news(feed, since)` fetches one's latest items."""
        if news is None:
            news = config.news
        self._news = news if callable(news) else (lambda: list(news))
        self._read_news = read_news
        self._news_read: dict[str, datetime] = {}  # when each feed was last read
        self._data = data
        if scans is None:
            scans = config.scans
        self._scans = scans if callable(scans) else (lambda: list(scans))
        self.asset_classes = asset_classes
        # your [filter], read again when the file changes (the run command passes one that does)
        self.criteria = criteria or (lambda: config.filter)
        self.feeds = list(feeds)
        self.on_signal = on_signal
        self.journal = scoped(journal)  # this strategy's events only
        self.config = config
        self.make_agent = make_agent
        self.signals = SignalQueue(journal)
        self.calendar = calendar or MarketCalendar()
        self._clock = clock

    def run_once(self) -> list[RunOutcome]:
        """Read the chat groups, handle every waiting signal, then every job that is due now."""
        outcomes = self.read_feeds()
        outcomes += self.run_scans()
        outcomes += self.read_news()
        for signal in self.signals.unhandled():
            origin = f"signal:{signal.signal_id}"
            queued = self._queued(origin)
            if queued:
                # A run stopped (killed, rebooted) after queuing a ticket but before the signal
                # was marked handled: running it again would queue the same trade twice.
                error = "interrupted after queuing a ticket"
                self.signals.mark_handled(signal, error, queued)
                outcomes.append(RunOutcome(origin, tuple(queued), "", error))
                continue
            why = self.criteria().why_not(signal)
            if why is not None:  # your criteria leave it out: the model never sees it
                self.signals.mark_handled(signal, "filtered", [], filtered=why)
                outcomes.append(RunOutcome(origin, (), f"left out by your filter: {why}"))
                continue
            outcome = self._run(
                self.config.signal_playbook,
                self.config.signal_model,
                origin,
                signal_prompt(signal, self.asset_classes),
            )
            if outcome.skipped and not outcome.tickets:
                self.signals.mark_handled(
                    signal, f"skipped: {outcome.error}", [], failed=True, skipped=True
                )
            elif outcome.error and outcome.tickets:
                # It failed after queuing a ticket: retrying would queue the same trade again.
                outcome = replace(outcome, error=f"{outcome.error} (after queuing a ticket)")
                self.signals.mark_handled(signal, outcome.error or "", list(outcome.tickets))
            elif outcome.error and self.signals.failed(signal, outcome.error) < SIGNAL_TRIES:
                outcome = replace(outcome, error=f"{outcome.error} (will try again)")
            else:
                self.signals.mark_handled(
                    signal,
                    outcome.error or "handled",
                    list(outcome.tickets),
                    failed=bool(outcome.error),
                    reason=outcome.answer,
                )
            outcomes.append(outcome)
        now = self._clock()
        for job in self.config.jobs:
            if job.due(now, self.last_run(job), self.calendar) and self._may_retry(job, now):
                outcome = self._run(job.playbook, job.model, f"job:{job.name}", job.prompt)
                self.journal.record(
                    "job_run",
                    {"job": job.name, "tickets": list(outcome.tickets), "error": outcome.error},
                )
                outcomes.append(outcome)
        return outcomes

    def read_feeds(self) -> list[RunOutcome]:
        """Queue the trade calls that arrived in the listed chats. Other messages are dropped."""
        failures = []
        for source, feed in self.feeds:
            try:
                messages = feed.poll()
            except Exception as exc:  # a chat app being down must not stop the run
                failures.append(RunOutcome(f"source:{source.ref}", (), "", _error(exc)))
                continue
            # some chats failed while others were read: keep what was read, report the rest
            errors = getattr(feed, "last_errors", None)
            if errors:
                failures.append(RunOutcome(f"source:{source.ref}", (), "", "; ".join(errors)))
            for message in messages:
                if not source.accepts(message.chat_id, message.author_handle):
                    continue
                call = parse_call(message.text, message.ts, crypto=source.crypto)
                if call is None:
                    continue
                signal = message_signal(message, call)
                if not self.signals.submit(signal):
                    continue
                why = source.filter.why_not(signal)
                if why is not None:  # this source's own criteria
                    self.signals.mark_handled(signal, "filtered", [], filtered=why)
                elif self.on_signal:
                    self.on_signal(signal)
        return failures

    def read_news(self) -> list[RunOutcome]:
        """Read each news feed that is due; each new headline about one of its symbols is an
        idea. A feed that can't be read is a failure, like a chat source's."""
        now = self._clock()
        failures = []
        for feed in self._news():
            last = self._news_read.get(feed.name)
            if self._read_news is None or (last is not None and now - last < feed.every):
                continue
            self._news_read[feed.name] = now
            since = now - feed.max_age
            try:
                items = self._read_news(feed, since)
            except Exception as exc:  # a news site being down must not stop the run
                failures.append(RunOutcome(f"source:{feed.source}", (), "", _error(exc)))
                continue
            sent = self._news_sent(feed, now)
            for item in items:
                if item.published < since:
                    continue
                for symbol in about(item, feed):
                    signal = news_signal(feed, item, symbol, now)
                    if not self.signals.submit(signal):
                        continue
                    why = feed.filter.why_not(signal)
                    if why is not None:
                        self.signals.mark_handled(signal, "filtered", [], filtered=why)
                        continue
                    sent += 1
                    if sent > feed.per_hour:
                        self.signals.mark_handled(
                            signal,
                            f"over {feed.name}'s limit of {feed.per_hour} ideas an hour, so "
                            "not sent to the agent",
                            [],
                        )
                    elif self.on_signal:
                        self.on_signal(signal)
        return failures

    def _news_sent(self, feed: News, now: datetime) -> int:
        """How many of `feed`'s ideas went to the agent in the last hour."""
        handled = self.signals.handled()
        sent = 0
        for e in self.journal.events(kind="signal", since=now - timedelta(hours=1)):
            raw = e.payload["signal"]
            if raw.get("source") != feed.source:
                continue
            done = handled.get(str(raw.get("signal_id")), {})
            if done.get("filtered") or str(done.get("outcome", "")).startswith("over "):
                continue
            sent += 1
        return sent

    def run_scans(self) -> list[RunOutcome]:
        """Each scan that is due: its rule on its symbols' daily bars, a signal per hit."""
        now = self._clock()
        outcomes = []
        for scan in self._scans():
            job = scan.job()
            if not job.due(now, self._last_scan(scan), self.calendar):
                continue
            if not self._may_rescan(scan, job.scheduled_for(now, self.calendar)):
                continue
            outcomes.append(self._scan(scan, now))
        return outcomes

    def _scan(self, scan: Scan, now: datetime) -> RunOutcome:
        origin = f"scan:{scan.name}"
        try:
            data = self._bars_feed()
            if data is None:
                raise RuntimeError("no market data to read daily bars from")
            result = run_scan(scan, data, now, self._held())
        except Exception as exc:  # one bad scan must not stop the loop
            failed = _error(exc)
            self.journal.record("scan_run", {"scan": scan.name, "signals": [], "error": failed})
            return RunOutcome(origin, (), "", failed)
        error: str | None = None
        if not result.looked and result.problems:
            error = "no symbol could be read: " + "; ".join(result.problems[:5])
        found = []
        for signal in result.signals:
            if self.signals.submit(signal):
                found.append(signal)
                if self.on_signal:
                    self.on_signal(signal)
        self.journal.record(
            "scan_run",
            {
                "scan": scan.name,
                "looked": result.looked,
                "signals": [s.signal_id for s in found],
                "problems": list(result.problems),
                "error": error,
            },
        )
        if error:
            return RunOutcome(origin, (), "", error)
        hits = ", ".join(
            f"{s.side.value if s.side else 'idea'} {s.instrument.symbol}" for s in found
        )
        answer = (
            f"{len(found)} new idea{'s' if len(found) != 1 else ''}: {hits}"
            if found
            else (f"the {scan.rule} rule fired on none of {result.looked} symbols")
        )
        if result.problems:
            answer += f" ({'; '.join(result.problems[:3])})"
        return RunOutcome(origin, (), answer)

    def _bars_feed(self) -> MarketDataPort | None:
        if callable(self._data) and not hasattr(self._data, "bars"):
            self._data = self._data()  # opened once, on the first scan
        return self._data  # type: ignore[return-value]

    def _held(self) -> set[str]:
        """The symbols this strategy holds, as its journal's fills say: a rule's sell is an
        idea only for those."""
        from ..journal.results import trade_results

        try:
            lots = trade_results(self.journal).open_lots
        except Exception:  # an odd journal must not stop a scan's buys
            return set()
        return {lot.symbol for lot in lots if lot.quantity > 0}

    def _last_scan(self, scan: Scan) -> datetime | None:
        runs = [
            e
            for e in self.journal.events(kind="scan_run")
            if e.payload["scan"] == scan.name and not e.payload.get("error")
        ]
        return runs[-1].ts if runs else None

    def _may_rescan(self, scan: Scan, when: datetime | None) -> bool:
        failed = [
            e
            for e in self.journal.events(kind="scan_run", since=when)
            if e.payload["scan"] == scan.name and e.payload.get("error")
        ]
        return len(failed) < SIGNAL_TRIES

    def last_run(self, job: Job) -> datetime | None:
        """When the job last ran without failing. A failed run is tried again on later
        passes, while its start window lasts, up to SIGNAL_TRIES times."""
        runs = [
            e
            for e in self.journal.events(kind="job_run")
            if e.payload["job"] == job.name and not e.payload.get("error")
        ]
        return runs[-1].ts if runs else None

    def _may_retry(self, job: Job, now: datetime) -> bool:
        when = job.scheduled_for(now, self.calendar)
        failed = [
            e
            for e in self.journal.events(kind="job_run", since=when)
            if e.payload["job"] == job.name and e.payload.get("error")
        ]
        return len(failed) < SIGNAL_TRIES

    def _run(self, playbook: str | None, model: str | None, origin: str, prompt: str) -> RunOutcome:
        before = self._queued(origin)
        try:
            agent = self.make_agent(playbook, model, origin, self.config.token_budget)
            result = agent.engine.run(agent.session, prompt)
        except Exception as exc:  # one bad run must not stop the loop
            # the run may have queued tickets before it failed; the journal knows which
            fresh = tuple(t for t in self._queued(origin) if t not in before)
            return RunOutcome(origin, fresh, "", _error(exc))
        if result.stop_reason == "usage_cap":
            return RunOutcome(origin, queued_tickets(result), "", result.text, skipped=True)
        return RunOutcome(origin, queued_tickets(result), result.text)

    def _queued(self, origin: str) -> list[str]:
        return [
            e.ticket_id or ""
            for e in self.journal.events(kind="queued")
            if e.payload.get("origin") == origin
        ]


def queued_tickets(result: TurnResult) -> tuple[str, ...]:
    tickets = []
    for run in result.tool_runs:
        res: Any = run.result
        if run.call.name in GATE_APPROVED and isinstance(res, dict):
            if res.get("outcome") == "queued":
                tickets.append(res["ticket_id"])
    return tuple(tickets)


def _error(exc: Exception) -> str:
    return f"{type(exc).__name__}: {exc}"
