"""`opentrader news`: the news feeds a strategy reads, and trying one now to see which
headlines would become ideas (nothing is queued)."""

from __future__ import annotations

import argparse
import sys
from datetime import UTC, datetime
from pathlib import Path

from ..triggers.config import AutomationConfig
from ..triggers.jobsfile import JobsFileError, add_news, remove_news
from ..triggers.news import about, news_signal, parse_news
from .common import automation_path, desk_news


def news_command(args: argparse.Namespace) -> int:
    what = getattr(args, "news_command", None)
    path = Path(getattr(args, "config", None) or automation_path()).expanduser()
    if what == "add":
        return _add(path, args)
    if what == "remove":
        try:
            gone = remove_news(path, args.name)
        except JobsFileError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        if not gone:
            print(f"error: no news feed called {args.name} in {path}", file=sys.stderr)
            return 2
        print(f"news feed {args.name} taken out of {path}")
        return 0
    if what == "try":
        return try_news(path, args)
    return list_news(path)


def _config(path: Path) -> AutomationConfig | None:
    try:
        return AutomationConfig.load(path)
    except (ValueError, OSError) as exc:
        print(f"error: {path}: {exc}", file=sys.stderr)
        return None


def list_news(path: Path) -> int:
    config = _config(path)
    if config is None:
        return 2
    if not config.news:
        print("no news feeds; add one with `opentrader news add wire --from alpaca --symbols NVDA`")
        return 0
    for feed in config.news:
        print(f"  {feed.name} · {feed.describe()}")
    print("each headline about a symbol is an idea for the agent; `opentrader news try NAME`")
    return 0


def _add(path: Path, args: argparse.Namespace) -> int:
    raw: dict[str, object] = {"name": args.name, "from": args.source}
    if args.symbols:
        raw["symbols"] = [s for item in args.symbols for s in item.replace(",", " ").split()]
    for key in ("watchlist", "url", "account", "user_agent"):
        if getattr(args, key, None):
            raw[key] = getattr(args, key)
    if args.form:
        raw["forms"] = [f.strip() for item in args.form for f in item.split(",") if f.strip()]
    if args.keyword:
        raw["keywords"] = [k.strip() for item in args.keyword for k in item.split(",") if k.strip()]
    try:
        feed = parse_news(raw)
        add_news(path, feed)
    except (ValueError, JobsFileError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"news feed {feed.name} added to {path}: {feed.describe()}")
    print("`opentrader run` (or the UI) reads it; the agent judges each headline, then you")
    return 0


def try_news(path: Path, args: argparse.Namespace) -> int:
    """Read one feed now and print which headlines would become ideas. Nothing is queued."""
    from .automation import news_reader

    config = _config(path)
    if config is None:
        return 2
    feeds = {f.name: f for f in desk_news(config)}
    feed = feeds.get(args.name)
    if feed is None:
        known = ", ".join(feeds) or "none"
        print(f"error: no news feed {args.name} on this strategy (feeds: {known})", file=sys.stderr)
        return 2
    now = datetime.now(UTC)
    since = now - feed.max_age
    try:
        items = news_reader(args.broker)(feed, since)
    except Exception as exc:  # noqa: BLE001 - said, not raised
        print(f"error: can't read {feed.name}: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(f"news {feed.name}: {feed.describe()}")
    shown = 0
    for item in items:
        if item.published < since:
            continue
        for symbol in about(item, feed):
            why = feed.filter.why_not(news_signal(feed, item, symbol, now))
            mark = f" (left out: {why})" if why else ""
            print(f"  {symbol} · {item.published:%H:%M} UTC · {item.headline[:120]}{mark}")
            shown += 1
    if not shown:
        minutes = int(feed.max_age.total_seconds() // 60)
        print(f"  no headline about its symbols in the last {minutes} minutes")
    print("nothing was queued: `opentrader run` hands each one to the agent")
    return 0
