"""Unattended runs: hand each new signal, and each scheduled job when it is due, to an agent.

The agent runs with nobody at the terminal. It has the same tools and risk checks as a chat,
but its order gate puts every ticket in the inbox instead of asking, and no standing rule
applies, so nothing it proposes is placed until the user approves it. `make_agent` builds a
fresh agent for each run (fresh broker state, fresh history), so one run can't steer the next.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

from ..core.models import Signal
from ..core.ports import SignalSource
from ..governance.calendar import MarketCalendar
from ..journal import Journal
from ..runtime.engine import Engine, Session, TurnResult
from .chat import message_signal, parse_call
from .config import AutomationConfig, Job, Source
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
    ) -> None:
        self.feeds = list(feeds)
        self.on_signal = on_signal
        self.journal = journal
        self.config = config
        self.make_agent = make_agent
        self.signals = SignalQueue(journal)
        self.calendar = calendar or MarketCalendar()
        self._clock = clock

    def run_once(self) -> list[RunOutcome]:
        """Read the chat groups, handle every waiting signal, then every job that is due now."""
        outcomes = self.read_feeds()
        for signal in self.signals.unhandled():
            origin = f"signal:{signal.signal_id}"
            outcome = self._run(
                self.config.signal_playbook, self.config.signal_model, origin, signal_prompt(signal)
            )
            if outcome.error and self.signals.failed(signal, outcome.error) < SIGNAL_TRIES:
                outcome = replace(outcome, error=f"{outcome.error} (will try again)")
            else:
                self.signals.mark_handled(signal, outcome.error or "handled", list(outcome.tickets))
            outcomes.append(outcome)
        now = self._clock()
        for job in self.config.jobs:
            if job.due(now, self.last_run(job), self.calendar):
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
                call = parse_call(message.text)
                if call is None:
                    continue
                signal = message_signal(message, call)
                if self.signals.submit(signal) and self.on_signal:
                    self.on_signal(signal)
        return failures

    def last_run(self, job: Job) -> datetime | None:
        runs = [e for e in self.journal.events(kind="job_run") if e.payload["job"] == job.name]
        return runs[-1].ts if runs else None

    def _run(self, playbook: str | None, model: str | None, origin: str, prompt: str) -> RunOutcome:
        try:
            agent = self.make_agent(playbook, model, origin, self.config.token_budget)
            result = agent.engine.run(agent.session, prompt)
        except Exception as exc:  # one bad run must not stop the loop
            return RunOutcome(origin, (), "", _error(exc))
        return RunOutcome(origin, queued_tickets(result), result.text)


def queued_tickets(result: TurnResult) -> tuple[str, ...]:
    tickets = []
    for run in result.tool_runs:
        res: Any = run.result
        if run.call.name == "propose_order" and isinstance(res, dict):
            if res.get("outcome") == "queued":
                tickets.append(res["ticket_id"])
    return tuple(tickets)


def _error(exc: Exception) -> str:
    return f"{type(exc).__name__}: {exc}"
