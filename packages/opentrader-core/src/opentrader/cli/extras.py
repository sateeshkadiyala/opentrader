"""`opentrader commands`, `opentrader watchlists` and `opentrader automations`: the plain-text
parts plugins bring, and adding an automation as a job in automation.toml."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from ..playbooks.extras import Automation, Extras, parse_at
from ..triggers.config import DAYS, AutomationConfig, Job, days_words
from ..triggers.jobsfile import JobsFileError, add_job, remove_jobs
from .common import automation_path, extras
from .desk import commands_help


def list_commands() -> int:
    print(commands_help(extras()))
    return 0


def list_watchlists(name: str | None = None) -> int:
    found = extras().watchlists
    if name:
        listed = found.get(name)
        if listed is None:
            known = ", ".join(sorted(found)) or "none"
            print(f"error: no watchlist {name} (on this desk: {known})", file=sys.stderr)
            return 2
        print(f"{listed.name}: {listed.description}" if listed.description else listed.name)
        print("  " + ", ".join(listed.symbols))
        return 0
    if not found:
        print("no watchlists; add one as ~/.opentrader/watchlists/NAME.toml, or from a pack")
        return 0
    for w in sorted(found.values(), key=lambda w: w.name):
        about = f": {w.description}" if w.description else ""
        print(f"  {w.name} ({len(w.symbols)} symbols){about}")
    return 0


def automations_command(args: argparse.Namespace) -> int:
    what = getattr(args, "automations_command", None)
    path = Path(getattr(args, "config", None) or automation_path()).expanduser()
    if what == "add":
        return add_automation(path, args.automation, args.name, args.at, args.days)
    if what == "remove":
        return remove_automation(path, args.job)
    return list_automations(path)


def list_automations(path: Path) -> int:
    found = extras()
    if not found.automations:
        print("no automations on this desk; a pack can bring some")
        return 0
    added = _added(path)
    for a in sorted(found.automations.values(), key=lambda a: a.name):
        jobs = added.get(a.name, [])
        state = f"added as {', '.join(jobs)}" if jobs else "not added"
        print(f"  {a.name} · {a.when()} · {state}")
        print(f"    {a.description}")
    print("add one with `opentrader automations add NAME`; it never places an order itself")
    return 0


def _added(path: Path) -> dict[str, list[str]]:
    try:
        config = AutomationConfig.load(path)
    except (ValueError, OSError):
        return {}
    out: dict[str, list[str]] = {}
    for job in config.jobs:
        if job.automation:
            out.setdefault(job.automation, []).append(job.name)
    return out


def automation_job(
    found: Extras, name: str, job_name: str | None, at: str | None, days: str | None
) -> Job:
    """The job `automations add` writes for automation `name`. Raises ValueError."""
    auto: Automation | None = found.automations.get(name)
    if auto is None:
        known = ", ".join(sorted(found.automations)) or "none"
        raise ValueError(f"no automation {name} on this desk (on it: {known})")
    if days is not None and days not in DAYS:
        raise ValueError("days must be market, weekdays, daily, or a weekday such as fridays")
    if auto.watchlist and auto.watchlist not in found.watchlists:
        raise ValueError(f"{name} needs the {auto.watchlist} watchlist, which isn't on this desk")
    job_name = (job_name or name).strip()
    if not job_name or len(job_name) > 64 or not job_name.isprintable():
        raise ValueError("the job's name must be one line of at most 64 characters")
    return Job(
        job_name,
        parse_at(at) if at else auto.at,
        auto.prompt,
        days or auto.days,
        auto.playbook,
        None,
        auto.watchlist,
        auto.plugin,
        auto.name,
    )


def add_automation(
    path: Path, name: str, job_name: str | None, at: str | None, days: str | None
) -> int:
    try:
        job = automation_job(extras(), name, job_name, at, days)
        add_job(path, job)
    except (ValueError, JobsFileError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"added job {job.name} to {path}: {job.at:%H:%M} New York, {days_words(job.days)}")
    print("anything it proposes waits in your inbox; restart `opentrader run` to pick it up")
    return 0


def remove_automation(path: Path, job_name: str) -> int:
    try:
        gone = remove_jobs(path, lambda j: j.name == job_name and bool(j.automation))
    except JobsFileError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if not gone:
        print(
            f"error: no job {job_name} added from an automation in {path}; "
            "jobs you wrote yourself are yours to edit",
            file=sys.stderr,
        )
        return 2
    print(f"took job {job_name} out of {path}")
    return 0
