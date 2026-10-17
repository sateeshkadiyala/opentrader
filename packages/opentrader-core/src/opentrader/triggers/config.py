"""What `opentrader run` does unattended, from `~/.opentrader/automation.toml`:

```toml
[signals]
playbook = "swing"          # the playbook that looks at each signal (optional)

[inbox]
ttl_minutes = 120           # an unapproved ticket expires after this long

[run]
token_budget = 200000       # per signal or job, so one runaway run can't spend a fortune

[[jobs]]
name = "morning-review"
at = "09:45"                # New York time
days = "market"             # market (trading days), weekdays or daily
playbook = "swing"
prompt = "Review my open positions against their plans. Propose exits where a plan broke."
```

A job runs once per day at its time. If `opentrader run` was not running then, the job is
skipped for that day rather than run hours late; a missed morning review is stale by noon.
"""

from __future__ import annotations

import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any, Literal

from ..governance.calendar import MARKET_TZ, MarketCalendar

Days = Literal["market", "weekdays", "daily"]
LATE_START = timedelta(minutes=30)  # how late a job may still start


@dataclass(frozen=True)
class Job:
    name: str
    at: time
    prompt: str
    days: Days = "market"
    playbook: str | None = None
    model: str | None = None

    def scheduled_for(self, now: datetime, calendar: MarketCalendar) -> datetime | None:
        """Today's run time in New York, or None when the job does not run today."""
        local = now.astimezone(MARKET_TZ)
        day = local.date()
        if self.days == "weekdays" and day.weekday() >= 5:
            return None
        if self.days == "market" and calendar.closure(day):
            return None
        return datetime.combine(day, self.at, MARKET_TZ)

    def due(self, now: datetime, last_run: datetime | None, calendar: MarketCalendar) -> bool:
        when = self.scheduled_for(now, calendar)
        if when is None or now < when or now - when > LATE_START:
            return False
        return last_run is None or last_run < when


@dataclass(frozen=True)
class AutomationConfig:
    signal_playbook: str | None = None
    signal_model: str | None = None
    inbox_ttl: timedelta = timedelta(hours=2)
    token_budget: int = 200_000
    jobs: tuple[Job, ...] = field(default_factory=tuple)

    @classmethod
    def load(cls, path: Path | None) -> AutomationConfig:
        if path is None or not path.exists():
            return cls()
        with path.open("rb") as fh:
            return cls.from_mapping(tomllib.load(fh))

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> AutomationConfig:
        unknown = set(data) - {"signals", "inbox", "run", "jobs"}
        if unknown:
            raise ValueError(f"unknown sections: {', '.join(sorted(unknown))}")
        signals = _table(data, "signals", {"playbook", "model"})
        inbox = _table(data, "inbox", {"ttl_minutes"})
        run = _table(data, "run", {"token_budget"})
        ttl = _number(inbox.get("ttl_minutes", 120), "inbox.ttl_minutes")
        budget = _number(run.get("token_budget", 200_000), "run.token_budget")
        jobs = tuple(_job(j) for j in data.get("jobs", []))
        names = [j.name for j in jobs]
        if len(names) != len(set(names)):
            raise ValueError("job names must be unique")
        return cls(
            signal_playbook=_text(signals, "playbook"),
            signal_model=_text(signals, "model"),
            inbox_ttl=timedelta(minutes=ttl),
            token_budget=int(budget),
            jobs=jobs,
        )


def _table(data: Mapping[str, Any], name: str, keys: set[str]) -> Mapping[str, Any]:
    table = data.get(name, {})
    if not isinstance(table, Mapping):
        raise ValueError(f"[{name}] must be a table")
    unknown = set(table) - keys
    if unknown:
        raise ValueError(f"unknown settings in [{name}]: {', '.join(sorted(unknown))}")
    return table


def _text(table: Mapping[str, Any], key: str) -> str | None:
    value = table.get(key)
    if value is not None and not isinstance(value, str):
        raise ValueError(f"{key} must be text")
    return value or None


def _number(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or value <= 0:
        raise ValueError(f"{name} must be a number above zero")
    return float(value)


def _job(raw: Any) -> Job:
    if not isinstance(raw, Mapping):
        raise ValueError("each [[jobs]] entry must be a table")
    allowed = {"name", "at", "prompt", "days", "playbook", "model"}
    unknown = set(raw) - allowed
    if unknown:
        raise ValueError(f"unknown job settings: {', '.join(sorted(unknown))}")
    name = raw.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("every job needs a name")
    prompt = raw.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError(f"job {name} needs a prompt")
    try:
        at = time.fromisoformat(str(raw.get("at", "")))
    except ValueError:
        raise ValueError(f"job {name}: at must be HH:MM, New York time") from None
    days = raw.get("days", "market")
    if days not in ("market", "weekdays", "daily"):
        raise ValueError(f"job {name}: days must be market, weekdays or daily")
    return Job(name.strip(), at, prompt.strip(), days, _text(raw, "playbook"), _text(raw, "model"))
