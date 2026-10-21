"""The chat pane of the web UI: conversations with the agent, the same as `opentrader chat`.

The model runs in a background thread so the page stays live. Where the terminal asks
"Place this order? [y/N]", the pane shows the ticket with Approve and Decline, and the agent
waits for the click. No answer within APPROVAL_WAIT counts as no, like Ctrl-C at the prompt.

Conversations are saved as JSON files (readable by the user only) so they survive a restart
and can be picked up again from the sidebar, with the model's context.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import threading
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from ..core.options import describe_contract
from ..governance import StandingRule, Ticket
from ..models.gateway import ToolCall
from ..runtime.engine import ToolRun
from ..tools import ToolSpec

APPROVAL_WAIT = 600.0  # seconds
MAX_MESSAGE = 4000
MODEL = re.compile(r"^[\w.-]+:[\w.:/@-]{1,100}$")
CHAT_ID = re.compile(r"^[0-9a-f]{12}$")


@dataclass
class Entry:
    """One line of the conversation. `role` is you, agent, tool, note, error or ask; an ask
    is a ticket or tool call waiting for Approve, and `answer` says how it ended. A ticket's
    `card` holds its parts for display; `text` is the same ticket as plain text."""

    role: str
    text: str
    ask_id: str | None = None
    answer: str | None = None
    card: dict[str, str] | None = None


@dataclass(frozen=True)
class ChatState:
    version: int
    entries: tuple[Entry, ...]
    busy: bool
    model: str | None
    ended: bool
    chat_id: str = ""
    title: str = ""
    playbook: str | None = None
    stopping: bool = False


@dataclass(frozen=True)
class ChatSummary:
    chat_id: str
    title: str
    updated: datetime


class Stopped(BaseException):
    """Raised inside the agent's thread when the user presses Stop. A BaseException, so the
    engine's own error handling doesn't take it for a failed tool."""


class ChatStore:
    """One JSON file per conversation, in a folder only the user can read."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder

    def list(self, limit: int = 30) -> list[ChatSummary]:
        out = []
        for path in self.folder.glob("*.json") if self.folder.is_dir() else ():
            try:
                data = json.loads(path.read_text())
                updated = datetime.fromisoformat(data["updated"])
                out.append(ChatSummary(data["id"], data.get("title") or "Chat", updated))
            except (OSError, ValueError, KeyError, TypeError):
                continue
        out.sort(key=lambda s: s.updated, reverse=True)
        return out[:limit]

    def load(self, chat_id: str) -> dict[str, Any] | None:
        if not CHAT_ID.match(chat_id):
            return None
        try:
            return json.loads((self.folder / f"{chat_id}.json").read_text())
        except (OSError, ValueError):
            return None

    def save(self, data: dict[str, Any]) -> None:
        self.folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = self.folder / f"{data['id']}.json"
        tmp = path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, default=str)
        os.replace(tmp, path)

    def delete(self, chat_id: str) -> None:
        if CHAT_ID.match(chat_id):
            (self.folder / f"{chat_id}.json").unlink(missing_ok=True)


def ticket_card(ticket: Ticket, equity: Decimal | None = None) -> dict[str, str]:
    """The parts of a ticket the chat shows as a card: what, how much, and what it risks."""
    i = ticket.intent
    if i.stop_price is not None and i.limit_price is not None:
        how = f"stop {i.stop_price} limit {i.limit_price}"
    elif i.stop_price is not None:
        how = f"stop {i.stop_price}"
    elif i.limit_price is not None:
        how = f"limit {i.limit_price}"
    else:
        how = "market"
    card = {
        "ticket": ticket.ticket_id,
        "side": i.side.value.upper(),
        "qty": f"{i.quantity.normalize():f}",
        "symbol": describe_contract(i.instrument),
        "how": how,
        "account": f"{ticket.mode} account {i.account_ref}",
        "checks": f"All {len(ticket.report.checks)} risk checks passed",
    }
    if ticket.mode == "live":
        card["live"] = "1"
    if ticket.est_notional is not None:
        card["est"] = f"${ticket.est_notional:,.2f}"
    if ticket.est_price is not None:
        card["price"] = f"{ticket.est_price}"
    if i.stop_loss is not None:
        card["stop"] = f"{i.stop_loss}"
        if ticket.est_price is not None:
            loss = abs(ticket.est_price - i.stop_loss) * i.quantity
            card["risk"] = f"${loss:,.2f}"
            if equity:
                card["risk_pct"] = f"{loss / equity:.2%} of equity"
    if i.take_profit is not None:
        card["target"] = f"{i.take_profit}"
        if ticket.est_price is not None and i.stop_loss is not None:
            risk = abs(ticket.est_price - i.stop_loss)
            if risk:
                card["reward"] = f"{abs(i.take_profit - ticket.est_price) / risk:.1f}R"
    if i.rationale:
        card["why"] = i.rationale
    if ticket.playbook:
        card["playbook"] = ticket.playbook
    return card


class WebChat:
    """`start(chat)` builds the agent session (the CLI's desk) with this chat's callbacks
    (`ask_ticket`, `ask_tool`, `on_event`, `on_auto_approve`) and its `model` and
    `playbook` choices. It runs on the first message, in the background thread, so a slow
    broker doesn't hold up the page."""

    def __init__(
        self,
        start: Callable[[WebChat], Any],
        describe_ticket: Callable[[Ticket], str],
        *,
        store: ChatStore | None = None,
        model: str | None = None,
        playbook: str | None = None,
        wait: float = APPROVAL_WAIT,
    ) -> None:
        self._start = start
        self._describe = describe_ticket
        self.store = store
        self.model = model  # what the user picked; None means the CLI's default
        self.playbook = playbook
        self._defaults = (model, playbook)  # what a new chat starts with
        self._wait = wait
        self._lock = threading.Lock()
        self._entries: list[Entry] = []
        self._asks: dict[str, tuple[threading.Event, list[bool]]] = {}
        self._version = 0
        self._busy = False
        self._ended = False
        self._stop = False
        self._desk: Any = None
        self._running_model: str | None = None
        self._history: list[dict[str, Any]] = []  # the model's context, kept across rebuilds
        self._chat_id = secrets.token_hex(6)
        self._created = datetime.now(UTC)
        self._thread: threading.Thread | None = None

    # -- the page's side -----------------------------------------------------------------
    def state(self) -> ChatState:
        with self._lock:
            entries = tuple(
                Entry(e.role, e.text, e.ask_id, e.answer, e.card) for e in self._entries
            )
            return ChatState(
                self._version,
                entries,
                self._busy,
                self._running_model or self.model,
                self._ended,
                self._chat_id,
                self._title(),
                self.playbook,
                self._stop,
            )

    def chats(self) -> list[ChatSummary]:
        return self.store.list() if self.store is not None else []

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
            self._stop = False
            self._add("you", text)
        self._thread = threading.Thread(target=self._run, args=(text,), daemon=True)
        self._thread.start()
        return None

    def answer(self, ask_id: str, yes: bool, real_money: bool = False) -> str:
        """Answer a waiting ticket or tool call. Approving a live ticket also needs
        `real_money`, the ticked "Real money" box."""
        with self._lock:
            entry = next((e for e in self._entries if e.ask_id == ask_id), None)
            if yes and entry is not None and (entry.card or {}).get("live") and not real_money:
                return "This is a live order: tick Real money to approve it."
            waiting = self._asks.pop(ask_id, None)
        if waiting is None:
            return "That was already answered."
        event, answer = waiting
        answer.append(yes)
        event.set()
        return "Approved." if yes else "Declined."

    def stop(self) -> str:
        """Stop after the model's current step; anything it was asking for is declined."""
        with self._lock:
            if not self._busy:
                return "Nothing to stop."
            self._stop = True
            self._version += 1
            asks = list(self._asks.values())
            self._asks.clear()
        for event, answer in asks:
            answer.append(False)
            event.set()
        return "Stopping after the current step."

    def reset(self) -> str:
        """Start a new chat, on the model and playbook the UI started with: a choice in the
        settings is for the chat it was made in."""
        with self._lock:
            if self._busy:
                return "Wait for the agent to finish, or press Stop, then start over."
            self._entries.clear()
            self._history = []
            self._desk = None  # a fresh session, and fresh connectors, on the next message
            self._running_model = None
            self.model, self.playbook = self._defaults
            self._ended = False
            self._chat_id = secrets.token_hex(6)
            self._created = datetime.now(UTC)
            self._version += 1
        return "New chat started."

    def open(self, chat_id: str) -> str:
        data = self.store.load(chat_id) if self.store is not None else None
        if data is None:
            return "That chat isn't saved here."
        with self._lock:
            if self._busy:
                return "Wait for the agent to finish, or press Stop, then switch chats."
            self._entries = [
                Entry(
                    e["role"],
                    e["text"],
                    None,
                    e.get("answer") or ("No answer; declined" if e["role"] == "ask" else None),
                    e.get("card"),
                )
                for e in data.get("entries", [])
            ]
            self._history = list(data.get("messages", []))
            self._chat_id = data["id"]
            self._created = datetime.fromisoformat(data.get("created") or data["updated"])
            self.model = data.get("model") or self.model
            self.playbook = data.get("playbook")
            self._running_model = None
            self._desk = None
            self._ended = False
            self._version += 1
        return f"Opened {data.get('title') or 'the chat'}."

    def delete(self, chat_id: str) -> str:
        if self.store is None:
            return "Chats aren't saved."
        with self._lock:
            if chat_id == self._chat_id:
                return "That's the open chat; start a new one first."
        self.store.delete(chat_id)
        return "Deleted."

    def configure(self, model: str | None, playbook: str | None) -> str:
        """Change the model or playbook. The conversation carries on with its context."""
        model = (model or "").strip() or None
        if model is not None and not MODEL.match(model):
            return (
                "A model is provider:name, such as ollama:qwen3.5 or anthropic:claude-sonnet-5-5."
            )
        with self._lock:
            if self._busy:
                return "Wait for the agent to finish first."
            if model == self.model and playbook == self.playbook:
                return ""
            if self._desk is not None:
                self._history = list(self._desk.session.messages)
            self.model, self.playbook = model, playbook
            self._desk, self._running_model = None, None
            self._version += 1
        label = model or "the default model"
        return f"Next replies use {label}" + (
            f" with the {playbook} playbook." if playbook else "."
        )

    def join(self, timeout: float | None = None) -> None:
        """Wait for the current reply (tests)."""
        if self._thread is not None:
            self._thread.join(timeout)

    # -- the agent's side ----------------------------------------------------------------
    def ask_ticket(self, ticket: Ticket) -> bool:
        equity = None
        try:
            if self._desk is not None and self._desk.broker is not None:
                equity = self._desk.broker.account().equity
        except Exception:
            pass  # the card shows the dollars at risk without the share of equity
        return self._ask(self._describe(ticket), ticket_card(ticket, equity))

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
        if self._stop:
            raise Stopped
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

    def _ask(self, text: str, card: dict[str, str] | None = None) -> bool:
        if self._stop:
            return False
        ask_id = secrets.token_hex(8)
        event = threading.Event()
        answer: list[bool] = []
        with self._lock:
            self._asks[ask_id] = (event, answer)
            entry = self._add("ask", text, ask_id)
            entry.card = card
        event.wait(self._wait)
        with self._lock:
            self._asks.pop(ask_id, None)
            yes = bool(answer and answer[0])
            entry.answer = "Approved" if yes else ("Declined" if answer else "No answer; declined")
            self._version += 1
        return yes

    def _run(self, text: str) -> None:
        before: list[dict[str, Any]] | None = None
        try:
            if self._desk is None:
                desk = self._start(self)
                if self._history:  # picking up a saved chat: its context, today's prompt
                    desk.session.messages[1:] = [
                        m for m in self._history if m.get("role") != "system"
                    ]
                    self._history = []
                with self._lock:
                    self._desk = desk
                    self._running_model = desk.model
            desk = self._desk
            before = list(desk.session.messages)
            result = desk.engine.run(desk.session, text)
            changed = desk.gate.sync() if desk.gate is not None else []
            with self._lock:
                for order in changed:
                    self._add("note", f"Order {order.order_id} is now {order.status.value}.")
                self._add("agent", result.text or "(no answer)")
                if result.stop_reason == "token_budget":
                    self._ended = True
                    self._add("note", "This chat used its token budget. Start a new chat.")
        except Stopped:
            if self._desk is not None and before is not None:
                # back to where it was, plus a record that the user stopped this one
                self._desk.session.messages[:] = [
                    *before,
                    {"role": "user", "content": text},
                    {"role": "assistant", "content": "(stopped by the user)"},
                ]
            with self._lock:
                self._add("note", "Stopped.")
        except Exception as exc:  # keep the pane alive on setup and provider errors
            with self._lock:
                self._add("error", f"{type(exc).__name__}: {exc}")
        finally:
            self._save()  # before the page sees the turn end, so the sidebar lists it
            with self._lock:
                self._busy = False
                self._stop = False
                self._version += 1

    def _save(self) -> None:
        if self.store is None:
            return
        with self._lock:
            if not self._entries:
                return
            messages = (
                list(self._desk.session.messages) if self._desk is not None else self._history
            )
            data = {
                "id": self._chat_id,
                "title": self._title(),
                "created": self._created.isoformat(),
                "updated": datetime.now(UTC).isoformat(),
                "model": self.model,
                "playbook": self.playbook,
                "entries": [
                    {k: v for k, v in asdict(e).items() if k != "ask_id"} for e in self._entries
                ],
                "messages": messages,
            }
        try:
            self.store.save(data)
        except OSError as exc:
            with self._lock:
                self._add("error", f"Couldn't save this chat: {exc}")

    def _title(self) -> str:
        """Callers hold the lock."""
        first = next((e.text for e in self._entries if e.role == "you"), "")
        first = " ".join(first.split())
        return first if len(first) <= 60 else first[:57].rstrip() + "..."

    def _add(self, role: str, text: str, ask_id: str | None = None) -> Entry:
        """Callers hold the lock."""
        entry = Entry(role, text, ask_id)
        self._entries.append(entry)
        self._version += 1
        return entry
