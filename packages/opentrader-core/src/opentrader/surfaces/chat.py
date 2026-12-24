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
import tempfile
import threading
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from ..core.models import OrderIntent, Side
from ..core.options import underlying_of
from ..core.paths import replace_file
from ..core.spreads import analyze, describe_intent, describe_legs, limit_words
from ..governance import GATE_APPROVED, Review, StandingRule, Ticket, sync_note
from ..models.gateway import ToolCall
from ..playbooks.extras import CommandHelp
from ..runtime.engine import ToolRun
from ..teams import Consult
from ..tools import ToolSpec

APPROVAL_WAIT = 600.0  # seconds
MAX_MESSAGE = 4000
MAX_TITLE = 80
MODEL = re.compile(r"^[\w.-]+:[\w.:/@-]{1,100}$")
CHAT_ID = re.compile(r"^[0-9a-f]{12}$")
# where each model provider's API key comes from (the environment, as aisuite reads it)
PROVIDER_KEYS = {
    "anthropic": "ANTHROPIC_API_KEY",
    "openai": "OPENAI_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "groq": "GROQ_API_KEY",
    "mistral": "MISTRAL_API_KEY",
    "deepseek": "DEEPSEEK_API_KEY",
    "xai": "XAI_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "together": "TOGETHER_API_KEY",
    "fireworks": "FIREWORKS_API_KEY",
    "cohere": "CO_API_KEY",
}
PROVIDER_NAMES = {
    "anthropic": "Anthropic",
    "openai": "OpenAI",
    "gemini": "Gemini",
    "groq": "Groq",
    "mistral": "Mistral",
    "deepseek": "DeepSeek",
    "xai": "xAI",
    "openrouter": "OpenRouter",
    "together": "Together",
    "fireworks": "Fireworks",
    "cohere": "Cohere",
    "ollama": "Ollama",
    "lmstudio": "LM Studio",
}
PICK_ANOTHER = "pick another model in the menu above"


def missing_key(model: str | None) -> str | None:
    """The environment variable a model's provider needs and doesn't have, or None (also
    for providers that need no key, such as Ollama)."""
    provider = (model or "").split(":", 1)[0].lower()
    key = PROVIDER_KEYS.get(provider)
    return key if key and not os.environ.get(key) else None


def shorten(text: str, limit: int = 120) -> str:
    """`text` on one line, cut at a word boundary with an ellipsis when it is too long."""
    text = " ".join(str(text).split())
    if len(text) <= limit:
        return text
    cut = text[: limit - 1]
    space = cut.rfind(" ")
    if space > limit // 2:
        cut = cut[:space]
    return cut.rstrip(" ,;:.-") + "…"


_SECRETS = [
    # provider key prefixes: sk-ant-..., sk-proj-..., gsk_..., xai-..., AIza...
    (re.compile(r"\b(?:sk|pk|rk|xai|gsk)[-_][A-Za-z0-9_-]{8,}|\bAIza[A-Za-z0-9_-]{20,}"), ""),
    # key=value, "api_key": "value", Bearer value
    (
        re.compile(
            r"(?i)\b((?:api[_-]?key|x-api-key|access[_-]?token|token|secret|password)"
            r"['\"]?\s*[:=]\s*['\"]?|bearer\s+)[^\s'\",}]+"
        ),
        r"\1",
    ),
    # anything long and random-looking
    (re.compile(r"\b[A-Za-z0-9_-]{32,}\b"), ""),
]


def redact(text: str) -> str:
    """Hide anything that looks like a key or token, so an error can be shown."""
    for pattern, keep in _SECRETS:
        text = pattern.sub((keep + "[hidden]") if keep else "[hidden]", text)
    return text


_KEY_TROUBLE = re.compile(
    r"(invalid|incorrect|missing|no) api[_ ]?key|api[_ ]?key (client option|not (valid|set|found)"
    r"|is (invalid|required|missing))"
)


def explain_error(exc: BaseException, model: str | None, instead: str = PICK_ANOTHER) -> str:
    """What went wrong with a reply, in words the user can act on: which key to set, which
    server to start, or else a short reason. Never echoes a key or token. `instead`: what
    else the user can do (pick another model in the chat's menu, by default)."""
    name = type(exc).__name__
    raw = str(exc)
    text = f"{name}: {raw}".lower()
    if name == "SetupError":  # ours, and already says what to fix
        return shorten(redact(raw), 300)
    provider, _, model_name = (model or "").partition(":")
    provider = provider.lower()
    who = PROVIDER_NAMES.get(provider, provider or "The model provider")
    key = PROVIDER_KEYS.get(provider)
    if "invalid provider" in text or ("provider" in text and "not" in text and "support" in text):
        return (
            f"There's no model provider called {provider!r}. A model is provider:name, such "
            f"as anthropic:claude-sonnet-5-5 or ollama:qwen3.5; {instead}."
        )
    auth = any(
        w in text
        for w in (
            "authentication",
            "x-api-key",
            "unauthorized",
            "permission_denied",
            "error code: 401",
            "error code: 403",
        )
    ) or bool(_KEY_TROUBLE.search(text))
    if auth:
        if key and not os.environ.get(key):
            return (
                f"No {who} key: set {key} in the terminal you start `opentrader ui` from, "
                f"then restart it, or {instead}."
            )
        where = f" in {key}" if key else ""
        return f"{who} refused the key{where}. Check it, or {instead}."
    if provider == "ollama" and any(
        w in text for w in ("connect", "refused", "unreachable", "timed out", "timeout")
    ):
        host = os.environ.get("OLLAMA_API_URL", "localhost:11434").split("://")[-1].rstrip("/")
        return (
            f"Can't reach Ollama at {host}. Is it running? Start it with `ollama serve`, "
            f"or {instead}."
        )
    if "connection" in text or "connecterror" in text or "timed out" in text:
        return f"Can't reach {who}: check your network connection, or {instead}."
    if any(w in text for w in ("credit balance", "insufficient_quota", "quota", "billing")):
        return (
            f"{who} says this account is out of credit or over its quota. Add credit, or {instead}."
        )
    if "rate_limit" in text or "rate limit" in text or "error code: 429" in text:
        return f"{who} is limiting requests right now. Wait a minute and try again, or {instead}."
    if "not_found" in text or "not found" in text or "error code: 404" in text:
        if provider == "ollama" and model_name:
            return (
                f"Ollama doesn't have {model_name}. Run `ollama pull {model_name}`, or {instead}."
            )
        return f"{who} has no model {model_name or model!r}. {instead.capitalize()}."
    if "overloaded" in text or "error code: 529" in text or "error code: 503" in text:
        return f"{who} is overloaded right now. Try again in a moment, or {instead}."
    reason = shorten(redact(raw.splitlines()[0] if raw.strip() else name), 200)
    return f"The reply failed ({name}): {reason}"


@dataclass
class Entry:
    """One line of the conversation. `role` is you, agent, tool, consult, note, error or ask;
    an ask is a ticket or tool call waiting for Approve, and `answer` says how it ended. A
    ticket's `card` holds its parts for display; `text` is the same ticket as plain text. A
    consult (the lead asking one of its team's specialists) keeps its parts in `card` too."""

    role: str
    text: str
    ask_id: str | None = None
    answer: str | None = None
    card: dict[str, str] | None = None


@dataclass(frozen=True)
class ChatState:
    """`model` is what the user picked (None for the default); `uses` is the model the next
    reply goes to, the default resolved."""

    version: int
    entries: tuple[Entry, ...]
    busy: bool
    model: str | None
    ended: bool
    chat_id: str = ""
    title: str = ""
    playbook: str | None = None
    stopping: bool = False
    uses: str | None = None
    team: str | None = None


@dataclass(frozen=True)
class ChatSummary:
    chat_id: str
    title: str
    updated: datetime
    model: str | None = None


class Stopped(BaseException):
    """Raised inside the agent's thread when the user presses Stop. A BaseException, so the
    engine's own error handling doesn't take it for a failed tool."""


class ChatStore:
    """One JSON file per conversation, in a folder only the user can read. `list` runs on
    every page, so each file's summary is kept, and a file is read again only when it
    changed (its modification time or size)."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self._lock = threading.Lock()
        self._summaries: dict[Path, tuple[tuple[int, int], ChatSummary | None]] = {}

    def list(self, limit: int | None = 30) -> list[ChatSummary]:
        """The newest `limit` chats (None for all of them), newest first."""
        out = []
        seen = set()
        for path in self.folder.glob("*.json") if self.folder.is_dir() else ():
            try:
                st = path.stat()
            except OSError:
                continue
            stamp = (st.st_mtime_ns, st.st_size)
            seen.add(path)
            with self._lock:
                cached = self._summaries.get(path)
            if cached is None or cached[0] != stamp:
                cached = (stamp, self._summary(path))
                with self._lock:
                    self._summaries[path] = cached
            if cached[1] is not None:
                out.append(cached[1])
        with self._lock:
            for gone in set(self._summaries) - seen:
                del self._summaries[gone]
        out.sort(key=lambda s: s.updated, reverse=True)
        return out[:limit]

    @staticmethod
    def _summary(path: Path) -> ChatSummary | None:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            updated = datetime.fromisoformat(data["updated"])
            return ChatSummary(
                data["id"], data.get("title") or "Chat", updated, data.get("model") or None
            )
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def load(self, chat_id: str) -> dict[str, Any] | None:
        if not CHAT_ID.match(chat_id):
            return None
        try:
            return json.loads((self.folder / f"{chat_id}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def save(self, data: dict[str, Any]) -> None:
        self.folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = self.folder / f"{data['id']}.json"
        # a temporary file of its own (mode 0600): two saves at once can't write into one
        fd, tmp = tempfile.mkstemp(dir=self.folder, prefix=f".{data['id']}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, default=str)
            replace_file(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def delete(self, chat_id: str) -> None:
        if CHAT_ID.match(chat_id):
            (self.folder / f"{chat_id}.json").unlink(missing_ok=True)

    def rename(self, chat_id: str, title: str) -> bool:
        """Give a saved chat its own title. Its place in the list (when it was last used)
        stays. False when there's no such chat."""
        data = self.load(chat_id)
        if data is None:
            return False
        data["title"] = data["custom_title"] = title
        self.save(data)
        return True


def ticket_card(ticket: Ticket, equity: Decimal | None = None) -> dict[str, str]:
    """The parts of a ticket the chat shows as a card: what, how much, and what it risks."""
    return order_card(
        ticket.intent,
        ticket.ticket_id,
        ticket.mode,
        est_price=ticket.est_price,
        est_notional=ticket.est_notional,
        checks=len(ticket.report.checks),
        equity=equity,
        playbook=ticket.playbook,
        review=ticket.review,
    )


def _price_words(price: Decimal) -> str:
    """A price as people read it: cents from a dollar up, below one at least four places
    and always three significant figures, so 0.00001234 is not shown as 0."""
    if not price.is_finite():
        return str(price)
    if abs(price) >= 1:
        return f"{price:,.2f}"
    if not price:
        return "0"
    places = max(4, -price.adjusted() + 2)
    return f"{price.quantize(Decimal(1).scaleb(-places)).normalize():f}"


def order_card(
    i: OrderIntent,
    ticket_id: str,
    mode: str,
    *,
    est_price: Decimal | None = None,
    est_notional: Decimal | None = None,
    checks: int | None = None,
    equity: Decimal | None = None,
    playbook: str | None = None,
    review: Review | None = None,
) -> dict[str, str]:
    """A card's parts from an order and its estimates: the chat's tickets and the inbox's.
    With the reviewer's verdict, `review` is ok, concern, reject or unavailable and
    `review_text` says it in a sentence."""
    if i.stop_price is not None and i.limit_price is not None:
        how = f"stop {i.stop_price} limit {i.limit_price}"
    elif i.stop_price is not None:
        how = f"stop {i.stop_price}"
    elif i.limit_price is not None:
        how = limit_words(i)
    else:
        how = "market"
    card = {
        "ticket": ticket_id,
        "side": i.side.value.upper(),
        "qty": f"{i.quantity.normalize():f}",
        "symbol": describe_intent(i),
        "how": how,
        "account": f"{mode} account {i.account_ref}",
        "checks": (
            f"All {checks} risk check{'s' * (checks != 1)} passed"
            if checks
            else "Risk checks passed"
        ),
    }
    if mode == "live":
        card["live"] = "1"
    if est_notional is not None:
        card["est"] = f"${est_notional:,.2f}"
    if est_price is not None:
        card["price"] = _price_words(est_price)
    if i.stop_loss is not None:
        card["stop"] = f"{i.stop_loss}"
        if est_price is not None:
            loss = abs(est_price - i.stop_loss) * i.quantity
            card["risk"] = f"${loss:,.2f}"
            if equity:
                card["risk_pct"] = f"{loss / equity:.2%} of equity"
    if i.legs:
        _spread_card(card, i, est_notional, equity)
    if i.take_profit is not None:
        card["target"] = f"{i.take_profit}"
        if est_price is not None and i.stop_loss is not None:
            risk = abs(est_price - i.stop_loss)
            if risk:
                card["reward"] = f"{abs(i.take_profit - est_price) / risk:.1f}R"
    if i.rationale:
        card["why"] = i.rationale
    if playbook:
        card["playbook"] = playbook
    if review is not None:
        card["review"] = review.verdict
        card["review_text"] = review.describe()
        if review.blocks:
            card["review_blocks"] = "1"
    return card


def _spread_card(
    card: dict[str, str], i: OrderIntent, est_notional: Decimal | None, equity: Decimal | None
) -> None:
    """A spread's parts: its legs, the net debit or credit in dollars, and its max loss and
    gain at expiry (the loss also as a share of equity)."""
    card["legs"] = describe_legs(i)
    card["link"] = underlying_of(i.instrument)  # the symbol page is the stock's
    card.pop("est", None)
    if est_notional is not None:
        card["net"] = f"${est_notional:,.2f} {'debit' if i.side is Side.BUY else 'credit'}"
    try:
        shape = analyze(i)
    except ValueError:
        return
    card["max_loss"] = f"${shape.max_loss:,.2f}"
    card["max_gain"] = f"${shape.max_gain:,.2f}"
    if equity:
        card["risk_pct"] = f"max loss {shape.max_loss / equity:.2%} of equity"


def consult_card(c: Consult) -> dict[str, str]:
    """A consult's parts for the chat's folded card: who was asked, what, and the answer."""
    card = {
        "role": c.role,
        "team": c.team,
        "model": c.model,
        "question": shorten(c.question, 600),
        "tools": ", ".join(c.tools),
        "seconds": f"{c.seconds:.1f}",
        "tokens": f"{c.tokens:,}",
    }
    if c.error:
        card["error"] = c.error
    else:
        card["answer"] = c.answer[:3000]
    return card


def consult_text(c: Consult) -> str:
    """A consult as one line of plain text."""
    said = f"no answer: {c.error}" if c.error else shorten(c.answer, 300)
    return f"Asked the {c.role}: {shorten(c.question, 200)} -> {said}"


class WebChat:
    """`start(chat)` builds the agent session (the CLI's desk) with this chat's callbacks
    (`ask_ticket`, `ask_tool`, `on_event`, `on_auto_approve`) and its `model`, `playbook`
    and `team_name` choices. It runs on the first message, in the background thread, so a slow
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
        resolve_model: Callable[..., str | None] | None = None,
        team: str | None = None,
        expand: Callable[[str], str | None] | None = None,
    ) -> None:
        self._start = start
        # /NAME words: the command's prompt (or ValueError saying what to type instead)
        self._expand = expand
        self._describe = describe_ticket
        # (model, playbook, team=...) -> the model a reply would use; team only when one is set
        self._resolve = resolve_model
        self.store = store
        self.model = model  # what the user picked; None means the CLI's default
        self.playbook = playbook
        self.team_name = team  # a team: the agent leads it and can consult its specialists
        self._defaults = (model, playbook, team)  # what a new chat starts with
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
        self._custom_title: str | None = None  # the user's own title, from Rename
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
                self._uses(),
                self.team_name,
            )

    def _uses(self) -> str | None:
        """Callers hold the lock."""
        if self._running_model:
            return self._running_model
        if self._resolve is not None:
            try:
                team = {"team": self.team_name} if self.team_name else {}
                return self._resolve(self.model, self.playbook, **team) or self.model
            except Exception:
                return self.model
        return self.model

    @property
    def desk(self) -> Any:
        """The agent session the chat runs on, once its first message started it."""
        with self._lock:
            return self._desk

    def chats(self, limit: int | None = 30) -> list[ChatSummary]:
        return self.store.list(limit) if self.store is not None else []

    def send(self, text: str) -> str | None:
        """Start the agent on `text`; returns why not when it can't take a message now."""
        text = text.strip()[:MAX_MESSAGE]
        if not text:
            return "Type a message first."
        prompt = text
        if text.startswith("/") and self._expand is not None:
            try:
                prompt = self._expand(text) or text
            except CommandHelp as shown:
                return str(shown)
            except ValueError as exc:
                return f"{str(exc)[0].upper()}{str(exc)[1:]}."
        with self._lock:
            if self._busy:
                return "The agent is still working on your last message."
            if self._ended:
                return "This chat used its token budget. Start a new chat."
            self._busy = True
            self._stop = False
            self._add("you", text)
        self._thread = threading.Thread(target=self._run, args=(prompt,), daemon=True)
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
            self.model, self.playbook, self.team_name = self._defaults
            self._ended = False
            self._chat_id = secrets.token_hex(6)
            self._created = datetime.now(UTC)
            self._custom_title = None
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
            self._custom_title = data.get("custom_title") or None
            self._created = datetime.fromisoformat(data.get("created") or data["updated"])
            self.model = data.get("model") or self.model
            self.playbook = data.get("playbook")
            self.team_name = data.get("team") or data.get("desk")  # "desk": saved before teams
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

    def rename(self, chat_id: str, title: str) -> str:
        """Give a chat its own title, in place of its first message."""
        title = " ".join(title.split())[:MAX_TITLE]
        if not title:
            return "Type a name for the chat."
        if self.store is None:
            return "Chats aren't saved."
        if not CHAT_ID.match(chat_id):
            return "That chat isn't saved here."
        with self._lock:
            current = chat_id == self._chat_id
            if current:
                self._custom_title = title
                self._version += 1
        if not self.store.rename(chat_id, title) and not current:
            return "That chat isn't saved here."
        return f"Renamed it {title}."

    def configure(self, model: str | None, playbook: str | None, team: str | None = None) -> str:
        """Change the model, playbook or team. The conversation carries on with its context."""
        model = (model or "").strip() or None
        if model is not None and not MODEL.match(model):
            return (
                "A model is provider:name, such as ollama:qwen3.5 or anthropic:claude-sonnet-5-5."
            )
        with self._lock:
            if self._busy:
                return "Wait for the agent to finish first."
            if (model, playbook, team) == (self.model, self.playbook, self.team_name):
                return ""
            if self._desk is not None:
                self._history = list(self._desk.session.messages)
            self.model, self.playbook, self.team_name = model, playbook, team
            self._desk, self._running_model = None, None
            self._version += 1
        label = model or "the default model"
        extras = [
            f"the {playbook} playbook" if playbook else "",
            f"the {team} team" if team else "",
        ]
        extra = " and ".join(e for e in extras if e)
        return f"Next replies use {label}" + (f" with {extra}." if extra else ".")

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
        if kind == "consult" and isinstance(data, Consult):
            with self._lock:
                entry = self._add("consult", consult_text(data))
                entry.card = consult_card(data)
            return
        if kind in ("tool_start", "tool_end") and self._consults(data):
            return  # the consult's own folded card says it, the error too
        if kind == "tool_start" and isinstance(data, ToolCall):
            args = json.dumps(data.arguments)
            line = ("tool", f"{data.name}({args if len(args) <= 160 else args[:157] + '...'})")
        elif kind == "tool_end" and isinstance(data, ToolRun) and not data.ok:
            line = ("error", f"{data.call.name} failed: {data.result}")
        elif kind == "tool_end" and isinstance(data, ToolRun) and data.call.name in GATE_APPROVED:
            res = data.result
            if isinstance(res, dict) and res.get("outcome") != "submitted":
                line = ("note", f"Ticket {res.get('ticket_id')}: {res.get('message')}")
        elif kind == "trimmed":
            line = ("note", f"Dropped the {data} oldest messages to keep the chat short.")
        if line:
            with self._lock:
                self._add(*line)

    def _consults(self, data: Any) -> bool:
        """Whether a tool event is the lead's ask_<role> call to its team."""
        call = data.call if isinstance(data, ToolRun) else data
        team = getattr(self._desk, "team", None)
        if team is None or not isinstance(call, ToolCall):
            return False
        return any(call.name == r.tool_name for r in team.roles)

    def _ask(self, text: str, card: dict[str, str] | None = None) -> bool:
        ask_id = secrets.token_hex(8)
        event = threading.Event()
        answer: list[bool] = []
        with self._lock:
            if self._stop:  # under the lock: a Stop between a check and the ask would miss it
                return False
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
                    note = sync_note(order)
                    if note:
                        self._add("note", f"{note[0].upper()}{note[1:]}.")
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
                self._add("error", explain_error(exc, self._uses()))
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
                "custom_title": self._custom_title,
                "created": self._created.isoformat(),
                "updated": datetime.now(UTC).isoformat(),
                "model": self.model,
                "playbook": self.playbook,
                "team": self.team_name,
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
        if self._custom_title:
            return self._custom_title
        first = next((e.text for e in self._entries if e.role == "you"), "")
        first = " ".join(first.split())
        return first if len(first) <= 60 else first[:57].rstrip() + "..."

    def _add(self, role: str, text: str, ask_id: str | None = None) -> Entry:
        """Callers hold the lock."""
        entry = Entry(role, text, ask_id)
        self._entries.append(entry)
        self._version += 1
        return entry
