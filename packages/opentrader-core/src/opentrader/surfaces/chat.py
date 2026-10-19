"""The chat pane of the web UI: one conversation with the agent, the same as `opentrader chat`.

The model runs in a background thread so the page stays live. Where the terminal asks
"Place this order? [y/N]", the pane shows the ticket with Approve and Decline, and the agent
waits for the click. No answer within APPROVAL_WAIT counts as no, like Ctrl-C at the prompt.
"""

from __future__ import annotations

import json
import secrets
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ..governance import StandingRule, Ticket
from ..models.gateway import ToolCall
from ..runtime.engine import ToolRun
from ..tools import ToolSpec

APPROVAL_WAIT = 600.0  # seconds
MAX_MESSAGE = 4000


@dataclass
class Entry:
    """One line of the conversation. `role` is you, agent, tool, note, error or ask; an ask
    is a ticket or tool call waiting for Approve, and `answer` says how it ended."""

    role: str
    text: str
    ask_id: str | None = None
    answer: str | None = None


@dataclass(frozen=True)
class ChatState:
    version: int
    entries: tuple[Entry, ...]
    busy: bool
    model: str | None
    ended: bool


class WebChat:
    """`start(chat)` builds the agent session (the CLI's desk) with this chat's callbacks:
    `ask_ticket`, `ask_tool`, `on_event` and `on_auto_approve`. It runs on the first message,
    in the background thread, so a slow broker doesn't hold up the page."""

    def __init__(
        self,
        start: Callable[[WebChat], Any],
        describe_ticket: Callable[[Ticket], str],
        *,
        wait: float = APPROVAL_WAIT,
    ) -> None:
        self._start = start
        self._describe = describe_ticket
        self._wait = wait
        self._lock = threading.Lock()
        self._entries: list[Entry] = []
        self._asks: dict[str, tuple[threading.Event, list[bool]]] = {}
        self._version = 0
        self._busy = False
        self._ended = False
        self._desk: Any = None
        self._model: str | None = None
        self._thread: threading.Thread | None = None

    # -- the page's side -----------------------------------------------------------------
    def state(self) -> ChatState:
        with self._lock:
            entries = tuple(Entry(e.role, e.text, e.ask_id, e.answer) for e in self._entries)
            return ChatState(self._version, entries, self._busy, self._model, self._ended)

    def send(self, text: str) -> str | None:
        """Start the agent on `text`; returns why not when it can't take a message now."""
        text = text.strip()[:MAX_MESSAGE]
        if not text:
            return "Type a message first."
        with self._lock:
            if self._busy:
                return "The agent is still working on your last message."
            if self._ended:
                return "This chat used its token budget. Start a new chat."
            self._busy = True
            self._add("you", text)
        self._thread = threading.Thread(target=self._run, args=(text,), daemon=True)
        self._thread.start()
        return None

    def answer(self, ask_id: str, yes: bool) -> str:
        with self._lock:
            waiting = self._asks.pop(ask_id, None)
        if waiting is None:
            return "That was already answered."
        event, answer = waiting
        answer.append(yes)
        event.set()
        return "Approved." if yes else "Declined."

    def reset(self) -> str:
        with self._lock:
            if self._busy:
                return "Wait for the agent to finish, or decline what it asks, then start over."
            self._entries.clear()
            self._desk = None  # a fresh session, and fresh connectors, on the next message
            self._ended = False
            self._version += 1
        return "New chat started."

    def join(self, timeout: float | None = None) -> None:
        """Wait for the current reply (tests)."""
        if self._thread is not None:
            self._thread.join(timeout)

    # -- the agent's side ----------------------------------------------------------------
    def ask_ticket(self, ticket: Ticket) -> bool:
        return self._ask(self._describe(ticket))

    def ask_tool(self, spec: ToolSpec, call: ToolCall) -> bool:
        return self._ask(f"{spec.name} wants to run with {json.dumps(call.arguments)}")

    def on_auto_approve(self, ticket: Ticket, rule: StandingRule) -> None:
        with self._lock:
            self._add(
                "note",
                f"{self._describe(ticket)}\nApproved by standing rule {rule.rule_id} "
                f"({rule.describe()}). Revoke it with `opentrader rules revoke {rule.rule_id}`.",
            )

    def on_event(self, kind: str, data: Any) -> None:
        line: tuple[str, str] | None = None
        if kind == "tool_start" and isinstance(data, ToolCall):
            args = json.dumps(data.arguments)
            line = ("tool", f"{data.name}({args if len(args) <= 160 else args[:157] + '...'})")
        elif kind == "tool_end" and isinstance(data, ToolRun) and not data.ok:
            line = ("error", f"{data.call.name} failed: {data.result}")
        elif kind == "tool_end" and isinstance(data, ToolRun) and data.call.name == "propose_order":
            res = data.result
            if isinstance(res, dict) and res.get("outcome") != "submitted":
                line = ("note", f"Ticket {res.get('ticket_id')}: {res.get('message')}")
        elif kind == "trimmed":
            line = ("note", f"Dropped the {data} oldest messages to keep the chat short.")
        if line:
            with self._lock:
                self._add(*line)

    def _ask(self, text: str) -> bool:
        ask_id = secrets.token_hex(8)
        event = threading.Event()
        answer: list[bool] = []
        with self._lock:
            self._asks[ask_id] = (event, answer)
            entry = self._add("ask", text, ask_id)
        event.wait(self._wait)
        with self._lock:
            self._asks.pop(ask_id, None)
            yes = bool(answer and answer[0])
            entry.answer = "Approved" if yes else ("Declined" if answer else "No answer; declined")
            self._version += 1
        return yes

    def _run(self, text: str) -> None:
        try:
            if self._desk is None:
                self._desk = self._start(self)
                with self._lock:
                    self._model = self._desk.model
            desk = self._desk
            result = desk.engine.run(desk.session, text)
            changed = desk.gate.sync() if desk.gate is not None else []
            with self._lock:
                for order in changed:
                    self._add("note", f"Order {order.order_id} is now {order.status.value}.")
                self._add("agent", result.text or "(no answer)")
                if result.stop_reason == "token_budget":
                    self._ended = True
                    self._add("note", "This chat used its token budget. Start a new chat.")
        except Exception as exc:  # keep the pane alive on setup and provider errors
            with self._lock:
                self._add("error", f"{type(exc).__name__}: {exc}")
        finally:
            with self._lock:
                self._busy = False
                self._version += 1

    def _add(self, role: str, text: str, ask_id: str | None = None) -> Entry:
        """Callers hold the lock."""
        entry = Entry(role, text, ask_id)
        self._entries.append(entry)
        self._version += 1
        return entry
