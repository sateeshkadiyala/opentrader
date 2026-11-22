"""`opentrader scans`: the backtest rules a strategy runs on its symbols daily, and trying one
now to see what it would find (nothing is queued)."""

from __future__ import annotations

import argparse
import sys
from datetime import UTC, datetime
from pathlib import Path

from ..backtest.strategies import STRATEGIES, StrategyError, parse_params
from ..triggers.config import AutomationConfig
from ..triggers.jobsfile import JobsFileError, add_scan, remove_scan
from ..triggers.scans import parse_scan, run_scan
from .common import SetupError, automation_path, desk_scans


def scans_command(args: argparse.Namespace) -> int:
    what = getattr(args, "scans_command", None)
    path = Path(getattr(args, "config", None) or automation_path()).expanduser()
    if what == "add":
        return _add(path, args)
    if what == "remove":
        if _remove(path, args.name):
            print(f"scan {args.name} taken out of {path}")
            return 0
        return 2
    if what == "try":
        return try_scan(path, args)
    return list_scans(path)


def _config(path: Path) -> AutomationConfig | None:
    try:
        return AutomationConfig.load(path)
    except (ValueError, OSError) as exc:
        print(f"error: {path}: {exc}", file=sys.stderr)
        return None


def list_scans(path: Path) -> int:
    config = _config(path)
    if config is None:
        return 2
    if not config.scans:
        print("no scans; add one with `opentrader scans add NAME --rule breakout --symbols AAPL`")
        print(f"rules: {', '.join(f'{n} ({c.summary})' for n, c in STRATEGIES.items())}")
        return 0
    for scan in config.scans:
        print(f"  {scan.name} · {scan.describe()}")
    print(
        "each rule that fires is an idea for the agent; `opentrader scans try NAME` shows today's"
    )
    return 0


def _add(path: Path, args: argparse.Namespace) -> int:
    raw: dict[str, object] = {"name": args.name, "rule": args.rule}
    if args.symbols:
        raw["symbols"] = [s for item in args.symbols for s in item.replace(",", " ").split()]
    if args.watchlist:
        raw["watchlist"] = args.watchlist
    if args.at:
        raw["at"] = args.at
    if args.days:
        raw["days"] = args.days
    try:
        if args.set:
            raw["settings"] = parse_params(args.set)
        scan = parse_scan(raw)
        add_scan(path, scan)
    except (ValueError, StrategyError, JobsFileError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"scan {scan.name} added to {path}: {scan.describe()}")
    print("`opentrader run` (or the UI) runs it; every idea it finds goes to the agent, then you")
    return 0


def _remove(path: Path, name: str) -> bool:
    try:
        if remove_scan(path, name):
            return True
    except JobsFileError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return False
    print(f"error: no scan called {name} in {path}", file=sys.stderr)
    return False


def try_scan(path: Path, args: argparse.Namespace) -> int:
    """Run one scan now and print what it finds. Nothing is queued or recorded."""
    from .results import open_data

    config = _config(path)
    if config is None:
        return 2
    scans = {s.name: s for s in desk_scans(config)}
    scan = scans.get(args.name)
    if scan is None:
        known = ", ".join(scans) or "none"
        print(f"error: no scan {args.name} on this strategy (scans: {known})", file=sys.stderr)
        return 2
    try:
        data = open_data(args.data, args.data_dir, args.broker)
    except SetupError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    result = run_scan(scan, data, datetime.now(UTC), held=set(args.held or ()))
    print(f"scan {scan.name}: {scan.describe()}")
    for signal in result.signals:
        print(f"  {signal.raw_text}")
    if not result.signals and result.looked:
        print(f"  the {scan.rule} rule fires on none of {result.looked} symbols today")
    elif not result.looked:
        print("  no symbol could be read:")
    for problem in result.problems:
        print(f"  {problem}")
    print("nothing was queued: `opentrader run` hands what a scan finds to the agent")
    return 0 if result.looked or not result.problems else 1
