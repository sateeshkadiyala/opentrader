"""Model usage: every model call metered in the journal, and monthly caps from usage.toml.

`MeteredGateway` wraps the model gateway. Before each call it asks the `UsageMeter` whether
a cap is reached, and refuses with `UsageCapReached` if so; after it, it records a
`model_usage` event: the model, the input and output tokens, and the surface that called
(chat, signal, job, desk:<role>, reviewer, doctor). A provider that reports no token counts
(Ollama often doesn't) is recorded as unknown, not guessed: those calls count as calls, not
tokens, so a cap doesn't hold them back.

usage.toml (env OPENTRADER_USAGE, default under OPENTRADER_HOME) is its own file, apart from
risk.toml, so whoever hosts opentrader can own it while the user keeps their risk limits:

    monthly_tokens = 5_000_000      # every model together; 0 or left out: no cap
    warn_pct = 80                   # a usage_warning event once a cap is this far used

    [models."anthropic:claude-sonnet-5-5"]
    monthly_tokens = 2_000_000      # this model's own cap (optional)
    input_per_million = 3.00        # dollars, for the estimated cost (optional)
    output_per_million = 15.00

No file means no caps, as before. A file that can't be read refuses every call until it is
fixed: a typo must not lift a cap. Months are calendar months in New York time. Each cap
warns once a month (`usage_warning`) and says once when it is reached (`usage_cap_reached`),
a cap raised during the month counting as a new one; the alerts pick both up. A call
already under way when the cap is reached finishes, so a month can end a little past its cap.

With OPENTRADER_HOSTED=1 the web UI shows the caps but can't change them.
"""

from __future__ import annotations

import os
import re
import sqlite3
import threading
import time
import tomllib
import weakref
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from ..core.paths import home
from ..journal import Journal
from ..models.gateway import AssistantTurn, ModelGateway, Usage, UsageCapReached
from .calendar import MARKET_TZ

MAX_TOKENS = 10**15  # a cap past this is a typo
DEFAULT_WARN_PCT = 80
RECORD_TRIES = 4  # writes of a call's usage, when the journal is busy
SURFACES = ("chat", "signal", "job", "reviewer", "doctor")  # and desk:<role>


def usage_path() -> Path:
    return Path(os.environ.get("OPENTRADER_USAGE") or home() / "usage.toml").expanduser()


def hosted() -> bool:
    """Whether this instance is hosted for someone else (OPENTRADER_HOSTED=1): its caps are
    the host's, set in usage.toml, never from the web UI."""
    return os.environ.get("OPENTRADER_HOSTED", "").strip().lower() in ("1", "true", "yes", "on")


def surface_for(source: str) -> str:
    """The surface a session's model calls count under, from `build_desk`'s source."""
    if source.startswith("signal:"):
        return "signal"
    if source.startswith("job:"):
        return "job"
    return "chat"


@dataclass(frozen=True)
class ModelCap:
    monthly_tokens: int = 0  # 0: no cap of its own
    input_per_million: Decimal | None = None
    output_per_million: Decimal | None = None


@dataclass(frozen=True)
class UsageLimits:
    monthly_tokens: int = 0  # 0: no cap
    warn_pct: int = DEFAULT_WARN_PCT  # 0: no warning
    models: Mapping[str, ModelCap] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path | None) -> UsageLimits:
        """Caps from a TOML file; a missing file means none."""
        if path is None or not path.exists():
            return cls()
        with path.open("rb") as fh:
            return cls.from_mapping(tomllib.load(fh))

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> UsageLimits:
        unknown = set(data) - {"monthly_tokens", "warn_pct", "models"}
        if unknown:
            raise ValueError(f"unknown usage settings: {', '.join(sorted(unknown))}")
        warn = _whole(data, "warn_pct", DEFAULT_WARN_PCT)
        if warn > 100:
            raise ValueError("warn_pct can be at most 100")
        models = data.get("models", {})
        if not isinstance(models, Mapping):
            raise ValueError('models must be tables, such as [models."anthropic:claude-haiku-4-5"]')
        caps = {}
        for model, table in models.items():
            if not isinstance(table, Mapping):
                raise ValueError(f'[models."{model}"] must be a table')
            extra = set(table) - {"monthly_tokens", "input_per_million", "output_per_million"}
            if extra:
                raise ValueError(f"unknown settings for {model}: {', '.join(sorted(extra))}")
            caps[str(model)] = ModelCap(
                _whole(table, "monthly_tokens", 0, model),
                _price(table, "input_per_million", model),
                _price(table, "output_per_million", model),
            )
        return cls(_whole(data, "monthly_tokens", 0), warn, caps)

    def cost(self, model: str, tally: Tally) -> Decimal | None:
        """The estimated dollars for `tally` of `model`, when usage.toml prices it."""
        cap = self.models.get(model)
        if cap is None or (cap.input_per_million is None and cap.output_per_million is None):
            return None
        million = Decimal(1_000_000)
        return (
            tally.input_tokens * (cap.input_per_million or 0)
            + tally.output_tokens * (cap.output_per_million or 0)
        ) / million


@dataclass
class Tally:
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    unknown: int = 0  # calls whose provider reported no token counts

    @property
    def tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    def add(self, payload: Mapping[str, Any]) -> None:
        self.calls += 1
        if payload.get("known", True):
            self.input_tokens += _count(payload.get("input_tokens"))
            self.output_tokens += _count(payload.get("output_tokens"))
        else:
            self.unknown += 1


@dataclass
class MonthUsage:
    start: datetime  # the month's first moment, New York time
    total: Tally = field(default_factory=Tally)
    by_model: dict[str, Tally] = field(default_factory=dict)
    by_surface: dict[str, Tally] = field(default_factory=dict)
    last_id: int = 0  # the last model_usage event counted

    def add(self, payload: Mapping[str, Any]) -> None:
        self.total.add(payload)
        self.by_model.setdefault(str(payload.get("model", "?")), Tally()).add(payload)
        self.by_surface.setdefault(str(payload.get("surface", "?")), Tally()).add(payload)

    def copy(self) -> MonthUsage:
        return MonthUsage(
            self.start,
            replace(self.total),
            {k: replace(v) for k, v in self.by_model.items()},
            {k: replace(v) for k, v in self.by_surface.items()},
            self.last_id,
        )


def month_start(now: datetime) -> datetime:
    local = now.astimezone(MARKET_TZ)
    return local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def month_name(start: datetime) -> str:
    return f"{start:%B %Y}"


_SHARED: weakref.WeakKeyDictionary[Journal, dict[str | None, UsageMeter]] = (
    weakref.WeakKeyDictionary()
)
_SHARED_LOCK = threading.Lock()


class UsageMeter:
    """This instance's model usage, read from the journal (where every process on it records
    its calls), and its caps, read from usage.toml whenever the file changes."""

    def __init__(
        self,
        journal: Journal,
        path: Path | None = None,
        *,
        clock: Callable[[], datetime] | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._sleep = sleep
        # its own connection, for calls that finish on another thread (the reviewer's, a
        # consult's); an in-memory journal can't be shared, so its usage is kept apart
        self.journal = Journal(
            journal.path,
            session_id=journal.session_id,
            clock=journal.clock,
            check_same_thread=False,
        )
        journal.on_close(self.journal.close)
        self.path = path
        self._clock = clock or journal.clock
        self._lock = threading.Lock()
        self._month: MonthUsage | None = None
        self._file: tuple[Any, ...] | None = None
        self._limits: UsageLimits | str = UsageLimits()  # str: why the file can't be read
        # (kind, month, scope, cap) known to be in the journal
        self._noted: set[tuple[str, str, str, int]] = set()

    @classmethod
    def of(cls, journal: Journal, path: Path | None) -> UsageMeter:
        """The meter for `journal` and `path`, made once and then shared: a session built
        for each signal, job or web click reuses it, and with it its connection and the
        month it has read, instead of reading the whole month from the journal again."""
        with _SHARED_LOCK:
            meters = _SHARED.setdefault(journal, {})
            key = str(path) if path is not None else None
            meter = meters.get(key)
            if meter is None:
                meter = meters[key] = cls(journal, path)
            return meter

    def limits(self) -> UsageLimits:
        """usage.toml's caps. Raises ValueError, saying why, when the file can't be read."""
        # Only a missing file means no caps: one that can't be looked at (no permission, a
        # file where a folder should be) refuses calls like one that can't be parsed. The
        # inode and ctime see a same-sized file swapped in within the same mtime tick.
        stamp: tuple[Any, ...] = ()
        failed: str | None = None
        try:
            if self.path is not None:
                st = self.path.stat()
                stamp = (st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size)
        except FileNotFoundError as exc:
            # Windows says "not found" for a path through a file; Linux and macOS say "not a
            # directory", the OSError below
            parents = self.path.parents if self.path is not None else ()
            if any(p.exists() and not p.is_dir() for p in parents):
                stamp, failed = ("unreadable",), str(exc)
        except OSError as exc:
            stamp, failed = ("unreadable",), str(exc)
        with self._lock:
            if stamp != self._file:
                try:
                    if failed is not None:
                        self._limits = failed
                    else:
                        self._limits = UsageLimits.load(self.path if stamp else None)
                except (ValueError, OSError) as exc:  # a TOMLDecodeError is a ValueError
                    self._limits = str(exc)
                self._file = stamp
            limits = self._limits
        if isinstance(limits, str):
            # a new exception each time: raising a kept one grows its traceback, and with it
            # every refused call's frames (and their messages), call after call
            raise ValueError(limits)
        return limits

    def month(self) -> MonthUsage:
        """This calendar month's usage so far, from the journal: a copy, so a page can go
        through it while another thread's call adds to the meter's own."""
        start = month_start(self._clock())
        with self._lock:
            if self._month is None or self._month.start != start:
                self._month = MonthUsage(start)
            month = self._month
            for e in self.journal.events(
                kind="model_usage", since=start.astimezone(UTC), after=month.last_id
            ):
                month.add(e.payload)
                month.last_id = e.id
            return month.copy()

    def check(self, model: str) -> None:
        """Raise UsageCapReached when a call to `model` would go past a cap."""
        try:
            limits = self.limits()
        except ValueError as exc:
            if hosted():  # the file and its folders are the provider's, not for the customer
                raise UsageCapReached(
                    "Model calls are refused: your provider's usage caps can't be read. "
                    "Ask them to fix it, and calls go through again."
                ) from None
            raise UsageCapReached(
                f"Model calls are refused: the usage caps in {self._where()} can't be read "
                f"({exc}). Fix the file, and calls go through again."
            ) from None
        month = self.month()
        over = self._over(limits, month, model)
        if over is not None:
            scope, used, cap = over
            self._once("usage_cap_reached", month, scope, used, cap)
            what = "model usage" if scope == "all" else f"usage of {scope}"
            raise UsageCapReached(
                f"This month's {what} cap is reached ({used:,} of {cap:,} tokens), so no "
                f"more model calls until {_next_month(month.start)} (New York time)"
                + (
                    ", or until your provider raises it."
                    if hosted()
                    else f", or until you raise monthly_tokens in {self._where()}."
                )
            )

    def record(self, model: str, surface: str, usage: Usage | None) -> None:
        """One call's usage, then a warning or a cap-reached event if it crossed one."""
        # a count below zero is the provider's mistake, and must not take tokens off the month
        tokens_in = _count(usage.input_tokens) if usage is not None else 0
        tokens_out = _count(usage.output_tokens) if usage is not None else 0
        known = tokens_in + tokens_out > 0
        payload = {
            "model": model,
            "surface": surface,
            "input_tokens": tokens_in if known else None,
            "output_tokens": tokens_out if known else None,
            "known": known,
        }
        # the call is already paid for: a busy journal (another process writing) must not
        # lose it, so try a few more times before giving up
        for attempt in range(RECORD_TRIES):
            try:
                self.journal.record("model_usage", payload)
                break
            except sqlite3.OperationalError:
                if attempt == RECORD_TRIES - 1:
                    raise
                self._sleep(0.5 * (attempt + 1))
        try:
            limits = self.limits()
        except ValueError:
            return  # the next call is refused, and says why
        month = self.month()
        for scope, used, cap in _caps(limits, month, model):
            if used >= cap:
                self._once("usage_cap_reached", month, scope, used, cap)
            elif limits.warn_pct and used * 100 >= cap * limits.warn_pct:
                self._once("usage_warning", month, scope, used, cap, limits.warn_pct)

    def _over(
        self, limits: UsageLimits, month: MonthUsage, model: str
    ) -> tuple[str, int, int] | None:
        return next(((s, u, c) for s, u, c in _caps(limits, month, model) if u >= c), None)

    def _once(
        self, kind: str, month: MonthUsage, scope: str, used: int, cap: int, pct: int = 0
    ) -> None:
        """Record `kind` for this month's `scope` and `cap` unless another process got there
        first. A cap raised during the month warns, and says it is reached, once more."""
        key = f"{month.start:%Y-%m}"
        # Once it is in the journal (written here or found there), every later call this
        # month skips the write-locked transaction: past the warning that's every call.
        noted = (kind, key, scope, cap)
        if noted in self._noted:
            return

        def first() -> bool:
            return not any(
                e.payload.get("month") == key
                and e.payload.get("scope") == scope
                and e.payload.get("cap") == cap
                for e in self.journal.events(kind=kind, since=month.start.astimezone(UTC))
            )

        payload: dict[str, Any] = {"month": key, "scope": scope, "used": used, "cap": cap}
        if pct:
            payload["warn_pct"] = pct
        self.journal.record_when(kind, payload, account_ref=None, allow=first)
        self._noted.add(noted)

    def _where(self) -> str:
        return str(self.path) if self.path is not None else "usage.toml"


class MeteredGateway:
    """A gateway whose calls are checked against the caps and recorded under `surface`."""

    def __init__(self, inner: ModelGateway, meter: UsageMeter, surface: str) -> None:
        self.inner = inner
        self.meter = meter
        self.surface = surface

    def on(self, surface: str) -> MeteredGateway:
        """The same gateway and meter, counting under another surface."""
        return MeteredGateway(self.inner, self.meter, surface)

    def complete(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        **settings: Any,
    ) -> AssistantTurn:
        self.meter.check(model)
        turn = self.inner.complete(model=model, messages=messages, tools=tools, **settings)
        self.meter.record(model, self.surface, turn.usage)
        return turn


def on_surface(gateway: ModelGateway, surface: str) -> ModelGateway:
    """`gateway` counting under `surface`, when it is metered."""
    return gateway.on(surface) if isinstance(gateway, MeteredGateway) else gateway


def save_caps(path: Path, monthly_tokens: int, warn_pct: int) -> None:
    """Set the overall cap and the warning in usage.toml, keeping its comments and models.
    Raises ValueError when the result wouldn't read back as those caps."""
    from .riskfile import _write_atomic

    old = path.read_text(encoding="utf-8") if path.exists() else ""
    current = UsageLimits.from_mapping(tomllib.loads(old)) if old else UsageLimits()
    lines = old.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    # top-level keys go before the first table; each replaces its own line
    end = next((i for i, line in enumerate(lines) if line.lstrip().startswith("[")), len(lines))
    while end > 0 and not lines[end - 1].strip():
        end -= 1
    for key, value in (("monthly_tokens", monthly_tokens), ("warn_pct", warn_pct)):
        at = next((i for i in range(end) if re.match(rf"\s*{key}\s*=", lines[i])), None)
        if at is None:
            lines.insert(end, f"{key} = {value}\n")
            end += 1
        else:
            lines[at] = f"{key} = {value}\n"
    text = "".join(lines)
    wanted = UsageLimits(monthly_tokens, warn_pct, current.models)
    if UsageLimits.from_mapping(tomllib.loads(text)) != wanted:
        raise ValueError("couldn't write usage.toml so it reads back the same; nothing saved")
    _write_atomic(path, text, prefix=".usage-")


def _caps(limits: UsageLimits, month: MonthUsage, model: str) -> list[tuple[str, int, int]]:
    """(scope, used, cap) for each cap a call to `model` counts against."""
    out = []
    if limits.monthly_tokens:
        out.append(("all", month.total.tokens, limits.monthly_tokens))
    own = limits.models.get(model)
    if own is not None and own.monthly_tokens:
        out.append((model, month.by_model.get(model, Tally()).tokens, own.monthly_tokens))
    return out


def _count(value: Any) -> int:
    """A token count: a whole number, zero or more. Anything else counts as 0."""
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return 0
    try:
        return max(int(value), 0)
    except (ValueError, OverflowError):  # "lots", nan, inf
        return 0


def _next_month(start: datetime) -> str:
    year, month = (start.year + 1, 1) if start.month == 12 else (start.year, start.month + 1)
    return f"{datetime(year, month, 1):%B} 1"


def _whole(data: Mapping[str, Any], name: str, default: int, model: str = "") -> int:
    value = data.get(name, default)
    where = f"{name} for {model}" if model else name
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{where} must be a whole number, zero or more")
    if value > MAX_TOKENS:
        raise ValueError(f"{where} is too large")
    return value


def _price(data: Mapping[str, Any], name: str, model: str) -> Decimal | None:
    value = data.get(name)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError(f"{name} for {model} must be a number of dollars")
    price = Decimal(str(value))
    if not price.is_finite() or price < 0:
        raise ValueError(f"{name} for {model} must be zero or more")
    return price
